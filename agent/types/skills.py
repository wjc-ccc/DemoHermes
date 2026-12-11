"""skills 数据契约。启动只使用目录里的文件；revision 只存在于版本库。"""
from __future__ import annotations
import hashlib
import json
import re
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field
from agent.types.perception.snapshot import ContextBlock


SkillSource = Literal["user", "system"]

_USER_ID = re.compile(r"^[A-Za-z0-9_.:@-]{1,128}$")


def frontmatter_value(raw: str) -> str:
    """把任意文本压成 JSON 字符串形式的单行 frontmatter 值。"""
    collapsed = re.sub(r"\s+", " ", (raw or "").replace("\x00", "")).strip()
    return json.dumps(collapsed, ensure_ascii=False)


def content_hash_of(body: str) -> str:
    return hashlib.sha256((body or "").encode("utf-8")).hexdigest()[:16]


def valid_user_id(raw: str | None) -> str | None:
    """用户身份必须符合 schema；空值或非法字符都不能用来召回 user 技能。"""
    text = (raw or "").strip()
    if not text or _USER_ID.fullmatch(text) is None:
        return None
    return text


class Skill(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str = Field(default_factory=str, description="技能名（目录名 == frontmatter name）")
    description: str = Field(default_factory=str, description="做什么 + 何时使用（Level 1 注入）")
    body: str = Field(default_factory=str, description="完整正文（Level 2 加载）")
    path: str = Field(default_factory=str, description="SKILL.md 所在路径")
    source: SkillSource = Field(default="system", description="user|system；缺省为 system")
    owner: str = Field(default="", description="source=user 时的所属用户；system 为空")

    @property
    def content_hash(self) -> str:
        """正文指纹，只标识本轮冻结的说明，不参与选择。"""
        return content_hash_of(self.body)

    def visible_to(self, user_id: str | None) -> bool:
        """system 始终可见。user 技能只有所属用户通过 schema 后才进入该用户的快照。"""
        if self.source != "user":
            return True
        caller = valid_user_id(user_id)
        return caller is not None and caller == self.owner

    def render(self) -> str:
        """渲染回 SKILL.md 全文；frontmatter 值一律经过单行化处理。"""
        lines = [
            "---",
            f"name: {self.name}",
            f"description: {frontmatter_value(self.description)}",
            f"source: {self.source}",
        ]
        if self.source == "user":
            lines.append(f"owner: {frontmatter_value(self.owner)}")
        lines.append("---")
        body = (self.body or "").strip()
        if not body.startswith("#"):
            body = f"# {self.name}\n\n{body}"
        return "\n".join(lines) + "\n\n" + body + "\n"


_SUMMARY_HEADER = (
    "## 可用技能（Skills）\n"
    "以下技能可显著提升特定任务的表现。当用户请求与某技能描述匹配时，"
    "先调用 use_skill 工具加载该技能的完整说明，再严格按说明执行。\n"
)


class SkillSnapshot(BaseModel):
    """一个 turn 冻结的技能快照。

    同一 turn 内多次模型迭代看到的摘要与正文完全一致。
    user_id 为空表示这次快照只含 system 技能。
    """

    model_config = ConfigDict(frozen=True)

    selected: tuple[Skill, ...] = ()
    user_id: str = ""

    def load(self, name: str) -> Skill | None:
        target = (name or "").strip()
        for ref in self.selected:
            if ref.name == target:
                return ref
        return None

    def render(self) -> tuple[ContextBlock, ...]:
        """Level 1：全部可见技能的名字和描述。"""
        if not self.selected:
            return ()
        summary = _SUMMARY_HEADER + "\n".join(f"- {ref.name}: {ref.description}" for ref in self.selected)
        return (ContextBlock(kind="skill", content=summary),)

    def render_loaded(self, name: str) -> str | None:
        """Level 2：use_skill 回注给模型的完整说明。"""
        ref = self.load(name)
        if ref is None:
            return None
        return f"已加载技能「{ref.name}」，请严格按以下说明执行：\n\n{ref.body}"


class SkillChangeResult(BaseModel):
    """导入、改属主或恢复的结果。revision 来自版本库，不来自文件。"""

    model_config = ConfigDict(frozen=True)

    ok: bool
    code: str
    name: str = ""
    revision: int = 0
    source: str = ""
    path: str = ""
    detail: str = ""


from agent.types.config import PolicyConfig


class SkillsConfig(PolicyConfig):
    directories: tuple[str, ...] = ("skills",)
