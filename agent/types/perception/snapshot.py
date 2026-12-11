"""模块快照 → Perception 的统一契约：各模块 freeze 出快照，快照自己 render 成上下文块。"""
from __future__ import annotations
from typing import Literal, Protocol
from pydantic import BaseModel, ConfigDict


ContextBlockKind = Literal["memory_manual", "skill", "tool_schemas"]


class ContextBlock(BaseModel):
    """快照渲染出的一段上下文；Perception 只按 kind 分级和排序，不解析正文。"""

    model_config = ConfigDict(frozen=True)

    kind: ContextBlockKind
    content: str = ""
    schemas: tuple[dict, ...] = ()  # 只有 tool_schemas 使用


class ContextSnapshot(Protocol):
    def render(self) -> tuple[ContextBlock, ...]: ...
