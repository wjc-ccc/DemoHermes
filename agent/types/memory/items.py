"""跨来源统一的轻量 MemoryItem 投影。"""
from __future__ import annotations
import hashlib
import re
import unicodedata
from datetime import datetime
from typing import Any, Literal, Mapping
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, computed_field, model_validator
from agent.types.memory.layers import MemoryLayer, validate_item_type
from agent.types.memory.scope import IdentityScope
from agent.types.memory.categories import (
    ExperienceOutcome,
    UserCardKind,
    UserCardStatus,
)


# 职责：定义上下文原子投影和结构化 User 卡，生成稳定事实的 slot_key。
# 边界：模型只负责提出 subject/attribute；这里不负责证据核验或 SQLite 写入。
# 关联：Validator 创建 UserMemoryItem，memory_store.py 负责持久化。


def content_sha256(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


_SLOT_ALIASES = {
    "用户": "user",
    "我": "user",
    "user": "user",
    "用户本人": "user",
    "本人": "user",
    "me": "user",
    "助手": "assistant",
    "回复": "assistant",
    "assistant": "assistant",
    "语言": "response_language",
    "回复语言": "response_language",
    "response_language": "response_language",
    "language": "response_language",
    "详细程度": "response_detail",
    "回复详细程度": "response_detail",
    "response_detail": "response_detail",
    "detail": "response_detail",
    "姓名": "display_name",
    "名字": "display_name",
    "display_name": "display_name",
}


def _slot_part(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).casefold().strip()
    value = _SLOT_ALIASES.get(value, value)
    return re.sub(r"[^\w\u3400-\u9fff]+", "_", value).strip("_")[:80]


def make_slot_key(kind: UserCardKind, subject: str, attribute: str) -> str:
    """由运行时生成稳定事实键；事实的具体取值不进入键名。"""
    if kind is UserCardKind.REUSABLE_EXPERIENCE:
        raise ValueError("经验观察不占用事实槽位")
    entity, facet = _slot_part(subject), _slot_part(attribute)
    if not entity or not facet:
        raise ValueError("事实必须给出明确的对象和属性")
    return f"{kind.value}:{entity}:{facet}"


class MemoryItem(BaseModel):
    """观测、召回和上下文候选共用的投影，不是万能持久化实体。"""

    model_config = ConfigDict(frozen=True)

    item_id: str
    layer: MemoryLayer
    type: str
    source_type: str
    source_ref: str
    scope: IdentityScope = Field(default_factory=IdentityScope)
    title: str | None = None
    content: str
    summary: str | None = None
    priority: int = Field(default=50, ge=0, le=100)
    content_hash: str
    created_at: datetime | None = None
    updated_at: datetime | None = None
    metadata: Mapping[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_layer_and_hash(self) -> "MemoryItem":
        validate_item_type(self.layer, self.type)
        if self.content_hash != content_sha256(self.content):
            raise ValueError("content_hash 与 content 不一致")
        return self


"""Policy 层原子文档投影。"""


class PolicyItem(MemoryItem):
    layer: Literal[MemoryLayer.POLICY] = MemoryLayer.POLICY
    path: str
    revision_ref: str | None = None
    managed: bool = True
    metadata: dict = Field(default_factory=dict)


"""Project 层原子文档投影。"""


class ProjectItem(MemoryItem):
    layer: Literal[MemoryLayer.PROJECT] = MemoryLayer.PROJECT
    path: str
    revision_ref: str | None = None
    metadata: dict = Field(default_factory=dict)


class CardSourceRefItem(BaseModel):
    """只保存真实引用，原文、时间和角色仍在运行事实中。"""

    model_config = ConfigDict(frozen=True, extra="forbid")
    source_type: Literal["message", "tool_call", "manual"]
    source_id: str = Field(min_length=1)


class UserMemoryItem(BaseModel):
    """卡片的最小业务协议；正文、来源和统计各保存一次。"""

    model_config = ConfigDict(frozen=True, extra="forbid")
    card_id: str = Field(validation_alias=AliasChoices("card_id", "item_id"))
    scope_key: str = Field(min_length=1)
    kind: UserCardKind
    slot_key: str | None = None
    payload: dict[str, str]
    keywords: tuple[str, ...] = ()
    source_refs: tuple[CardSourceRefItem, ...] = ()
    status: UserCardStatus = UserCardStatus.ACTIVE
    revision: int = Field(default=1, ge=1)
    updated_at: datetime | None = None
    used_count: int = Field(default=0, ge=0)
    judge_count: int = Field(default=0, ge=0)
    effective_count: int = Field(default=0, ge=0)
    helpful_count: int = Field(default=0, ge=0)
    harmful_count: int = Field(default=0, ge=0)
    embedding: dict | None = None

    @model_validator(mode="after")
    def validate_card(self):
        if self.kind is UserCardKind.REUSABLE_EXPERIENCE:
            required = {
                "applicability",
                "action",
                "outcome",
                "limitations",
                "outcome_status",
            }
            if set(self.payload) - required - {"subject"} or not required <= set(
                self.payload
            ):
                raise ValueError("经验必须且只能包含业务经验字段")
            ExperienceOutcome(self.payload["outcome_status"])
            # Upper bounds are runtime policy, checked by MemoryValidator.
            if not self.keywords:
                raise ValueError("经验至少需要一个检索词")
            if self.slot_key is not None:
                raise ValueError("经验不占事实槽位")
        else:
            required = {"subject", "attribute", "content"}
            if set(self.payload) != required:
                raise ValueError("事实必须给出对象、属性和正文")
            if self.slot_key != make_slot_key(
                self.kind, self.payload["subject"], self.payload["attribute"]
            ):
                raise ValueError("事实槽位与正文归属不一致")
        if any(not self.payload[k].strip() for k in required):
            raise ValueError("卡片业务字段不能为空")
        if (
            not self.helpful_count + self.harmful_count
            <= self.effective_count
            <= self.judge_count
            <= self.used_count
        ):
            raise ValueError("使用计数不满足包含关系")
        if self.embedding is not None:
            import math

            if (
                set(self.embedding) != {"model", "vector"}
                or not isinstance(self.embedding["model"], str)
                or not self.embedding["model"]
            ):
                raise ValueError("向量缓存只保存模型和向量")
            vector = self.embedding["vector"]
            if (
                not isinstance(vector, (list, tuple))
                or not vector
                or any(
                    isinstance(x, bool)
                    or not isinstance(x, (int, float))
                    or not math.isfinite(x)
                    for x in vector
                )
            ):
                raise ValueError("向量必须包含有限数值")
        return self
