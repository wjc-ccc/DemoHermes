"""
SkillRegistry — 技能注册表（只读面）

启动只扫描目录，不读版本库：
    data/skills/<skill_name>/SKILL.md

freeze 冻结本轮快照：列出全部可见技能的名字和描述，正文只在 use_skill 时展示
    - system 技能始终进入快照
    - user 技能只有 caller 的 user_id 通过 schema 且等于 owner 才进入
    - 调用方身份不合法时，快照里只有 system 技能

重名不静默覆盖：先扫描到的保留，冲突记录 error 并跳过。
"""
from __future__ import annotations

import logging
from pathlib import Path


from agent.types.skills import Skill, SkillSnapshot, SkillsConfig, valid_user_id
from agent.core.skills.base import SkillParseError
from ..provider import ROOT

from agent.core.skills.base import load_skill

logger = logging.getLogger(__name__)

class SkillRegistry:
    def __init__(self, skill_dirs: list[Path] | None = None) -> None:
        self._skill_dirs = list(
            skill_dirs if skill_dirs is not None else
            (ROOT / "data" / directory for directory in SkillsConfig().directories)
        )
        self._skills: dict[str, Skill] = {}
        self.reload()

    def get_tools(self):
        from .skill_tool import UseSkillTool
        return (UseSkillTool(self),)

    def reload(self) -> None:
        """重新扫描 skill_dirs。先建完整映射再替换，避免并发读到空表。"""
        scanned: dict[str, Skill] = {}
        for directory in self._skill_dirs:
            self._scan_dir(directory, scanned)
        self._skills = scanned

    def _scan_dir(self, directory: Path, scanned: dict[str, Skill]) -> None:
        if not directory.exists():
            return
        for skill_file in sorted(directory.glob("*/SKILL.md")):
            try:
                skill = load_skill(skill_file)
            except SkillParseError:
                logger.exception("技能文件解析失败，已跳过: %s", skill_file)
                continue
            kept = scanned.get(skill.name)
            if kept is not None:
                logger.error(
                    "技能重名冲突，保留先扫描到的: name=%s kept=%s skipped=%s",
                    skill.name, kept.path, skill.path,
                )
                continue
            scanned[skill.name] = skill

    def register(self, skill: Skill) -> None:
        """显式注册（测试与内存装配用）；扫描路径不走这里。"""
        self._skills[skill.name] = skill
        logger.info(
            "注册技能 name=%s source=%s owner=%s path=%s",
            skill.name, skill.source, skill.owner, skill.path,
        )

    def get(self, name: str) -> Skill | None:
        return self._skills.get(name)

    def list_skills(self) -> list[str]:
        return list(self._skills)

    def loaded(self) -> list[Skill]:
        """目录里已通过解析的全部技能，不做用户过滤。"""
        return list(self._skills.values())

    def freeze(self, *, user_id: str | None = None) -> SkillSnapshot:
        """冻结本 turn 全部可见技能（摘要 + 正文）。不读取版本库。"""
        caller = valid_user_id(user_id)
        candidates = sorted(
            (skill for skill in self._skills.values() if skill.visible_to(caller)),
            key=lambda s: s.name,
        )
        return SkillSnapshot(
            selected=tuple(candidates),
            user_id=caller or "",
        )
