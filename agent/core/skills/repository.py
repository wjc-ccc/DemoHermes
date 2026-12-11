"""
SkillRepository — 技能版本库

目录是启动事实。本模块只做三件事：
    - record：文件内容和最新版本不同时，向 SQLite 追加一版
    - import_skill：把技能写成 source=system；已有 user 技能拒绝覆盖
    - assign_user：把已有技能改成某个用户所有
    - restore：把指定修订写回文件，不更新注册表

revision 只在 skill_versions 里按技能名递增。记录失败不影响目录加载。
"""
from __future__ import annotations

import logging
import os
import re
import threading
import uuid
from pathlib import Path

from agent.types.skills import Skill, SkillChangeResult, content_hash_of, valid_user_id
from agent.core.skills.base import SkillParseError, load_skill, normalize_skill_name

logger = logging.getLogger(__name__)


class SkillRepository:
    def __init__(self, skills_root: Path | str, *, db=None) -> None:
        self._root = Path(skills_root)
        self._db = db
        self._lock = threading.RLock()

    @property
    def root(self) -> Path:
        return self._root

    def record(self, skills: list[Skill]) -> None:
        """扫描之后调用。哈希没变不写库；写库失败只记日志。"""
        if self._db is None:
            return
        try:
            with self._lock:
                with self._db.write() as conn:
                    for skill in skills:
                        self._append_if_changed(conn, skill)
        except Exception:
            logger.exception("技能版本记录失败")

    def import_skill(self, *, name: str, description: str, body: str) -> SkillChangeResult:
        """直接导入。source 固定为 system。"""
        skill_name = normalize_skill_name(name)
        description = (description or "").strip()
        body = (body or "").strip()
        if not skill_name or not description or not body:
            return SkillChangeResult(ok=False, code="invalid", name=skill_name, detail="需要 name、description 和 body")
        path = self._path_for(skill_name)
        if path is None:
            return SkillChangeResult(ok=False, code="invalid", name=skill_name, detail="非法路径")
        existing = self._read(path)
        if self._owned_by_user(path, existing):
            return SkillChangeResult(
                ok=False, code="user_owned", name=skill_name, source="user",
                path=str(path), detail="同名技能属于用户，导入不能覆盖",
            )
        skill = Skill(
            name=skill_name, description=description, body=body,
            path=str(path), source="system",
        )
        return self._save(skill, code="imported" if existing is None else "updated")

    def assign_user(self, name: str, owner: str) -> SkillChangeResult:
        """把目录里的技能切换为指定用户所有。"""
        skill_name = normalize_skill_name(name)
        user = valid_user_id(owner)
        if not skill_name or user is None:
            return SkillChangeResult(ok=False, code="invalid_owner", name=skill_name, detail="需要合法的技能名和 owner")
        path = self._path_for(skill_name)
        current = self._read(path) if path is not None else None
        if current is None:
            return SkillChangeResult(ok=False, code="not_found", name=skill_name, detail="技能不存在")
        skill = current.model_copy(update={"source": "user", "owner": user, "path": str(path)})
        return self._save(skill, code="assigned")

    def restore(self, name: str, revision: int) -> SkillChangeResult:
        """把版本库中的正文写回文件。调用方需要再扫描目录，注册表不会在这里更新。"""
        skill_name = normalize_skill_name(name)
        path = self._path_for(skill_name)
        if self._db is None or path is None or revision < 1:
            return SkillChangeResult(ok=False, code="no_backup", name=skill_name, detail="没有可恢复的版本")
        try:
            with self._db.read() as conn:
                row = conn.execute(
                    "SELECT body, source FROM skill_versions WHERE name=? AND revision=?",
                    (skill_name, revision),
                ).fetchone()
        except Exception:
            logger.exception("读取技能版本失败 name=%s revision=%s", skill_name, revision)
            return SkillChangeResult(ok=False, code="no_backup", name=skill_name, detail="版本库不可读")
        if row is None:
            return SkillChangeResult(ok=False, code="no_backup", name=skill_name, revision=revision, detail="目标版本不存在")
        try:
            self._replace_text(path, row[0])
        except OSError as exc:
            return SkillChangeResult(ok=False, code="write_failed", name=skill_name, detail=str(exc))
        return SkillChangeResult(
            ok=True, code="restored", name=skill_name, revision=revision,
            source=row[1], path=str(path),
        )

    def _save(self, skill: Skill, *, code: str) -> SkillChangeResult:
        path = Path(skill.path)
        try:
            self._replace_text(path, skill.render())
        except OSError as exc:
            return SkillChangeResult(ok=False, code="write_failed", name=skill.name, detail=str(exc))
        stored = skill.model_copy(update={"path": str(path)})
        revision = self._append_one(stored)
        return SkillChangeResult(
            ok=True, code=code, name=skill.name, revision=revision,
            source=skill.source, path=str(path),
        )

    def _append_one(self, skill: Skill) -> int:
        if self._db is None:
            return 0
        try:
            with self._lock:
                with self._db.write() as conn:
                    return self._append_if_changed(conn, skill)
        except Exception:
            logger.exception("技能版本记录失败 name=%s", skill.name)
            return 0

    def _append_if_changed(self, conn, skill: Skill) -> int:
        text = self._file_text(skill)
        digest = content_hash_of(text)
        latest = conn.execute(
            "SELECT revision, content_hash FROM skill_versions WHERE name=? ORDER BY revision DESC LIMIT 1",
            (skill.name,),
        ).fetchone()
        if latest is not None and latest[1] == digest:
            return int(latest[0])
        revision = int(latest[0]) + 1 if latest is not None else 1
        from agent.core.storage.sqlite.codec import milliseconds

        conn.execute(
            "INSERT INTO skill_versions (name, source, revision, description, body, content_hash, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (skill.name, skill.source, revision, skill.description, text, digest, milliseconds()),
        )
        return revision

    def _file_text(self, skill: Skill) -> str:
        path = Path(skill.path) if skill.path else None
        if path is not None and path.is_file():
            return path.read_text(encoding="utf-8")
        return skill.render()

    def _owned_by_user(self, path: Path, skill: Skill | None) -> bool:
        if skill is not None:
            return skill.source == "user"
        if not path.is_file():
            return False
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            return False
        return re.search(r"(?m)^source:\s*user\b", text) is not None

    def _read(self, path: Path | None) -> Skill | None:
        if path is None or not path.is_file():
            return None
        try:
            return load_skill(path)
        except SkillParseError:
            logger.exception("技能解析失败 path=%s", path)
            return None

    def _path_for(self, name: str) -> Path | None:
        if not name:
            return None
        path = (self._root / name / "SKILL.md").resolve()
        try:
            path.relative_to(self._root.resolve())
        except ValueError:
            return None
        return path

    def _replace_text(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"SKILL.md.tmp.{uuid.uuid4().hex[:8]}")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
