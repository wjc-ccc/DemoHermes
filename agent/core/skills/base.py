"""
Skill — SKILL.md 解析与渲染

文件只保留启动需要的字段：

    ---
    name: weekly_report
    description: 把零散工作记录整理成结构化周报。当用户要求写周报时使用。
    source: system
    ---

source 缺省为 system。source=user 时必须带通过 schema 的 owner，否则整份文件跳过。
frontmatter 损坏或 name 与目录名不一致同样跳过，不把无法确认的内容放进上下文。
"""
from __future__ import annotations

import json
import re
from pathlib import Path


from agent.types.skills import Skill, SkillSource, valid_user_id

_SOURCES: frozenset[str] = frozenset(("user", "system"))
_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]+$")
_FRONTMATTER_KEYS = frozenset(("name", "description", "source", "owner"))


class SkillParseError(ValueError):
    """SKILL.md 无法被安全解析；调用方必须跳过该文件而不是猜测。"""


def normalize_skill_name(raw: str) -> str:
    """技能名的唯一规范形式：目录名与 frontmatter name 都用它，避免身份分裂。"""
    return re.sub(r"[^a-zA-Z0-9_-]+", "_", (raw or "").strip()).strip("_").lower()


def _unquote_frontmatter(raw: str) -> str:
    text = (raw or "").strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        try:
            return str(json.loads(text))
        except json.JSONDecodeError:
            return text
    return text


def _split_frontmatter(text: str, path: Path) -> tuple[dict[str, str], str]:
    if not text.startswith("---"):
        raise SkillParseError(f"缺少 frontmatter: {path}")
    end = text.find("\n---", 3)
    if end == -1:
        raise SkillParseError(f"frontmatter 未闭合: {path}")
    meta: dict[str, str] = {}
    for line in text[3:end].strip().splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if ":" not in stripped:
            raise SkillParseError(f"frontmatter 行不是 key: value: {stripped!r}")
        key, _, value = stripped.partition(":")
        key = key.strip()
        if key in _FRONTMATTER_KEYS:
            meta[key] = _unquote_frontmatter(value.strip())
    return meta, text[end + 4 :].strip()


def _parse_source(meta: dict[str, str]) -> tuple[SkillSource, str]:
    raw = (meta.get("source") or "system").strip().lower()
    if raw not in _SOURCES:
        raise SkillParseError(f"source 非法: {raw!r}")
    if raw == "system":
        return "system", ""
    owner = valid_user_id(meta.get("owner"))
    if owner is None:
        raise SkillParseError("user 技能必须带合法 owner")
    return "user", owner


def load_skill(path: Path) -> Skill:
    """严格解析 SKILL.md；任何无法确认的元数据都抛 SkillParseError。"""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SkillParseError(f"读取失败: {path}") from exc
    meta, body = _split_frontmatter(text, path)
    source, owner = _parse_source(meta)
    name = normalize_skill_name(meta.get("name") or path.parent.name)
    if not name or name != path.parent.name.lower():
        raise SkillParseError(
            f"name 与目录名不一致: name={name!r} dir={path.parent.name!r}"
        )
    if not _NAME_RE.match(name):
        raise SkillParseError(f"name 含非法字符: {name!r}")
    return Skill(
        name=name,
        description=meta.get("description", ""),
        body=body,
        path=str(path),
        source=source,
        owner=owner,
    )
