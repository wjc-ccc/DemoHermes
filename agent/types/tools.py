"""tools 数据契约。"""
from __future__ import annotations
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Protocol, Any
from pydantic import BaseModel as PydanticModel, Field, model_validator
from agent.types.action.policy import ToolPolicy
from agent.types.memory.mutation import MemoryMutationItem
from agent.types.memory.scope import IdentityScope
from agent.types.model import ToolCallRequest
from agent.types.perception.snapshot import ContextBlock
from agent.types.skills import SkillSnapshot


def tool_output(text: str = "", /, **fields) -> dict:
    """一份工具结果。text 回注模型，其余键给程序读取。"""
    return {**fields, "text": text}


class ToolCallResult(PydanticModel):
    """工具执行的统一结果。output.text 回注模型；ok=False 时 error 回注给模型自我修正。"""

    ok: bool = Field(default=True, description="是否执行成功")
    output: dict = Field(default_factory=lambda: {"text": ""})
    error: str | None = Field(default=None, description="失败原因")
    pending_mutation: MemoryMutationItem | None = None
    readback_reference: str | None = None

    @model_validator(mode="after")
    def _text_is_string(self):
        if not isinstance(self.output, dict):
            self.output = {"text": ""}
        text = self.output.get("text")
        if not isinstance(text, str):
            self.output["text"] = "" if text is None else str(text)
        return self

    @property
    def text(self) -> str:
        return self.output.get("text") or ""

    def with_text(self, text: str) -> ToolCallResult:
        return self.model_copy(update={"output": {**self.output, "text": text}})


@dataclass(frozen=True)
class ToolInvocationContext:
    session_id: str = ""
    turn_id: str = ""
    session_key: str = ""
    source_message_id: str | None = None
    memory_scope: IdentityScope | None = None
    skills: SkillSnapshot | None = None
    agent_id: str = "main"
    actor_id: str = ""
    role: str = "user"
    channel: str = ""
    idempotency_key: str | None = None

    @property
    def scope_key(self) -> str:
        if self.memory_scope is not None:
            return self.memory_scope.storage_key
        import hashlib
        import json
        value = {"channel": self.channel, "actor": self.actor_id,
                 "session": self.session_id if not self.actor_id else None}
        return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
            separators=(",", ":")).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ToolSnapshot:
    """一个 turn 冻结的可用工具；所有迭代发给模型同一份 schema。"""

    _schemas: tuple[dict, ...] = ()

    def __init__(self, schemas=()):
        object.__setattr__(self, "_schemas", deepcopy(tuple(schemas)))

    @property
    def schemas(self) -> tuple[dict, ...]:
        return deepcopy(self._schemas)

    def render(self) -> tuple[ContextBlock, ...]:
        return (ContextBlock(kind="tool_schemas", schemas=self.schemas),)


@dataclass
class ActionContract:
    """工具自身声明的执行契约；实现细节不产生第二套注册信息。"""

    policy: ToolPolicy
    operations: dict[str, ToolPolicy] = field(default_factory=dict)
    adapter: Any = None
    output_schema: dict | None = None
    pre_guards: tuple = ()
    post_guards: tuple = ()


class ToolDefinition(Protocol):
    """工具装配需要的定义；不依赖具体 Tool 基类。"""

    name: str
    description: str
    parameters: dict

    action_contract: ActionContract | None
    def execute(self, arguments: dict, *, context: ToolInvocationContext) -> ToolCallResult: ...


class ToolProvider(Protocol):
    """能力模块显式提供工具定义。"""

    def get_tools(self) -> tuple[ToolDefinition, ...]: ...
