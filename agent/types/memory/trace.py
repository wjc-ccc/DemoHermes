"""Memory execution evidence. Operations own their inputs and results, not event categories."""
from __future__ import annotations
import time
import uuid
from pydantic import BaseModel, ConfigDict, Field, model_validator


def trace_identity(prefix: str, *parts: object) -> str:
    return uuid.uuid5(uuid.NAMESPACE_URL, ":".join((prefix, *(str(p) for p in parts)))).hex


def now_ms() -> int:
    return int(time.time() * 1000)


class MemoryStep(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)
    step_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    name: str
    parent_step_id: str | None = None
    started_at: int = Field(default_factory=now_ms)
    finished_at: int | None = None
    duration_ms: int | None = Field(default=None, ge=0)
    status: str = "running"
    inputs: dict = Field(default_factory=dict)
    outputs: dict = Field(default_factory=dict)
    error: str | None = None
    source_refs: tuple[str, ...] = ()
    turn_ids: tuple[str, ...] = ()


class MemoryRun(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)
    version: int = 1
    run_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    scope_key: str
    name: str
    started_at: int = Field(default_factory=now_ms)
    finished_at: int | None = None
    status: str = "running"
    job_ids: tuple[str, ...] = ()
    inputs: dict = Field(default_factory=dict)
    outputs: dict = Field(default_factory=dict)
    steps: tuple[MemoryStep, ...] = ()
    error: str | None = None

    @model_validator(mode="after")
    def valid_tree(self):
        seen = set()
        for step in self.steps:
            if step.step_id in seen or step.parent_step_id is not None and step.parent_step_id not in seen:
                raise ValueError("Memory steps must have unique IDs and parents before children")
            seen.add(step.step_id)
        return self


class MemoryTrace(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    trace_id: str
    turn_id: str
    session_id: str
    scope_key: str
    started_at: int
    finished_at: int
    status: str
