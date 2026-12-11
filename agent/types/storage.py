"""SQLite Store 对调用方暴露的结果；Job 统一使用毫秒时间。"""
from __future__ import annotations
from dataclasses import dataclass
from typing import Any
import time
import uuid
from pydantic import BaseModel, ConfigDict, Field


@dataclass(frozen=True)
class ArchivedMessage:
    session_id: str
    message_id: str
    content_text: str
    created_at: float

class AuditEntry(BaseModel):
    model_config = ConfigDict(frozen=True)

    audit_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    at: float = Field(default_factory=time.time)
    actor: str
    op: str
    target: str = "memory"
    content_preview: str = ""
    turn_id: str | None = None
    reason: str = ""
    admitted: bool = True
    scope_key: str = ""


from dataclasses import dataclass
from pydantic import Field, model_validator
from agent.types.config import PolicyConfig, PositiveInt, PositiveFloat


class StorageConfig(PolicyConfig):
    database_filename: str = "agent.db"
    timeout_seconds: PositiveFloat = 5.0
    list_limit: PositiveInt = 100
    memory_list_limit: PositiveInt = 50
    debug_session_default_limit: PositiveInt = 100
    max_job_list_limit: PositiveInt = 1000
    debug_session_limit: PositiveInt = 500
