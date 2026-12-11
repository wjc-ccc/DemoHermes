"""Action 私有的本轮执行状态；身份始终引用同一份调用上下文。"""
from __future__ import annotations
from pydantic import BaseModel, ConfigDict, Field, field_serializer
from agent.types.action.policy import Toolset
from agent.types.tools import ToolInvocationContext


class ActionContext(BaseModel):
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)
    invocation: ToolInvocationContext
    toolset: Toolset
    contract_hashes: dict[str, str] = Field(default_factory=dict)
    contracts: dict[str, dict] = Field(default_factory=dict)
    plan_source_verified: bool = False
    compensates_entry_id: str | None = None
    plan_id: str | None = None
    step_id: str | None = None
    segment_id: str | None = None
    step_lease_token: str | None = None
    target_ref: str | None = None
    target_version: str | None = None
    max_iterations: int | None = None

    @field_serializer("invocation")
    def serialize_invocation(self, invocation):
        from dataclasses import fields
        return {field.name: (value.model_dump(mode="json") if hasattr(value, "model_dump") else value)
                for field in fields(invocation) if field.name != "skills"
                for value in (getattr(invocation, field.name),)}

    @property
    def agent_id(self):
        return self.invocation.agent_id

    @property
    def actor_id(self):
        return self.invocation.actor_id

    @property
    def role(self):
        return self.invocation.role

    @property
    def scope_key(self):
        return self.invocation.scope_key

    @property
    def session_id(self):
        return self.invocation.session_id

    @property
    def session_key(self):
        return self.invocation.session_key

    @property
    def turn_id(self):
        return self.invocation.turn_id

    @property
    def source_message_id(self):
        return self.invocation.source_message_id

    @property
    def memory_scope(self):
        return self.invocation.memory_scope

    @property
    def skills(self):
        return self.invocation.skills

