"""perception / result 数据契约。"""
from __future__ import annotations
from dataclasses import dataclass, field
from typing import Literal
from pydantic import BaseModel, Field

from agent.types.perception.priority import Priority
from agent.types.context import Anchor, AdmissionVerdict
from agent.types.perception.admission import AdmissionAction, AdmissionMode
from agent.types.perception.anchor import AnchorConfig




Decision = Literal["selected", "compressed", "lazyload", "dropped"]


AnchorStatus = Literal[
    "not_needed",
    "reused",
    "created",
    "extended",
    "raw_fallback",
]


class PerceptionRecord(BaseModel):
    """构建期来源选择结果，供曝光记录使用；不进入持久化 trace。"""

    item_name: str
    priority: Priority
    decision: Decision
    reason: str
    kind: str = ""
    # shadow 下也记录，用来和 active 对照。
    admission_action: AdmissionAction | None = None
    admission_reason: str = ""


class PerceptionMetrics(BaseModel):
    """一轮 Perception 构建的唯一聚合指标来源。"""

    trace_id: str = Field(default="", exclude=True)
    build_duration_ms: int = 0
    trigger_input_tokens: int | None = None
    compression_trigger_tokens: int | None = None
    admission_projected_count: int = 0
    protected_error_missing_count: int = 0
    anchor_status: AnchorStatus = "not_needed"
    anchor_covered_turns: int = 0
    anchor_builder_attempts: int = 0
    anchor_error_code: str | None = None
    admission_mode: AdmissionMode = "off"
    admission_candidates: int = 0
    admission_judged_count: int = 0
    admission_judge_failures: int = 0
    admission_judge_latency_ms: int = 0
    admission_rule_count: int = 0
    admission_trimmed_count: int = 0
    admission_deferred_count: int = 0
    admission_missed_count: int = 0

    def event_data(self) -> dict:
        """EventBus 的稳定摘要；逐条 records 不进入事件。"""
        return self.model_dump(exclude={"trace_id"})


class PerceptionResult(BaseModel):
    """PerceptionBuilder.build 的唯一返回值。"""

    messages: list[dict]
    tool_schemas: tuple[dict, ...] = ()
    metrics: PerceptionMetrics
    included_message_ids: tuple[str, ...] = ()
    included_experience_ids: tuple[str, ...] = ()
    applied_admission_message_ids: tuple[str, ...] = ()
    output_token_limit: int | None = Field(default=None, ge=1)

