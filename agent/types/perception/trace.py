"""perception / trace 数据契约。"""
from __future__ import annotations
from pydantic import BaseModel, ConfigDict, Field
from agent.types.perception.result import PerceptionMetrics, PerceptionRecord
from typing import Literal
from agent.types.model_usage import cache_hit_rate, cached_input_tokens, normalized_usage


class ModelCallSnapshot(BaseModel):
    """One real model attempt, including failures and unmodified provider usage."""

    model_config = ConfigDict(frozen=True)
    attempt: int = Field(ge=1)
    provider: str | None = None
    model: str | None = None
    started_at: float
    finished_at: float
    duration_ms: int = Field(ge=0)
    usage: dict = Field(default_factory=dict)
    input_token_count: int | None = Field(default=None, ge=0)
    output_token_count: int | None = Field(default=None, ge=0)
    error: str | None = None
    purpose: str = "main"
    finish_reason: str | None = None
    response_id: str | None = None
    served_model: str | None = None
    system_fingerprint: str | None = None


def response_metadata(response) -> dict:
    raw = getattr(response, "raw", None)
    values = {"finish_reason": getattr(response, "finish_reason", None) or None}
    for field, name in (("response_id", "id"), ("served_model", "model"), ("system_fingerprint", "system_fingerprint")):
        value = raw.get(name) if isinstance(raw, dict) else getattr(raw, name, None)
        values[field] = value if isinstance(value, str) else None
    return values


class ModelCallSummary(BaseModel):
    """perception_traces.builds_json 中的一次调用；只含测量值，不存请求和原始 usage。"""
    model_config = ConfigDict(frozen=True)
    purpose: str = "main"
    attempt: int = Field(ge=1)
    provider: str | None = None
    model: str | None = None
    duration_ms: int = Field(ge=0)
    finish_reason: str | None = None
    error_text: str | None = None
    input_token_count: int | None = Field(default=None, ge=0)
    output_token_count: int | None = Field(default=None, ge=0)
    cached_input_tokens: int | None = Field(default=None, ge=0)

    @classmethod
    def from_call(cls, call: ModelCallSnapshot):
        incoming, outgoing = normalized_usage(call.usage)
        return cls(purpose=call.purpose, attempt=call.attempt, provider=call.provider,
                   model=call.served_model or call.model, duration_ms=call.duration_ms,
                   finish_reason=call.finish_reason, error_text=call.error, input_token_count=incoming,
                   output_token_count=outgoing, cached_input_tokens=cached_input_tokens(call.usage))


class PerceptionBuildSummary(PerceptionMetrics):
    """perception_traces.builds_json 中的一次构建；指标字段与 PerceptionMetrics 同名。"""
    model_config = ConfigDict(frozen=True)
    iteration: int = Field(ge=1)
    status: Literal["built", "failed"] = "built"
    error_text: str | None = None
    calls: tuple[ModelCallSummary, ...] = ()
    records: tuple[PerceptionRecord, ...] = ()

    @property
    def model_calls(self):
        return tuple(call for call in self.calls if call.purpose == "main")

    @property
    def auxiliary_calls(self):
        return tuple(call for call in self.calls if call.purpose != "main")


class PerceptionTraceSnapshot(BaseModel):
    """Quality counters for the in-process window, without empty P3 statistics."""
    n: int
    build_failures: int
    anchor_failures: int
    judge_failures: int
    protected_error_missing_count: int
    projected_count: int
    readback_missed_count: int
    readback_miss_rate: float | None


class PerceptionTurnTrace(BaseModel):
    model_config = ConfigDict(frozen=True)
    trace_id: str
    builds: tuple[PerceptionBuildSummary, ...] = ()

    @property
    def metrics(self) -> PerceptionMetrics | None:
        """从逐次构建计算整轮指标，提交时写入本轮轨迹的汇总列。"""
        if not self.builds:
            return None
        values = self.builds
        summed = ("build_duration_ms", "anchor_builder_attempts", "admission_judged_count",
                  "admission_judge_failures", "admission_judge_latency_ms", "admission_rule_count",
                  "admission_trimmed_count", "admission_deferred_count", "admission_projected_count",
                  "admission_missed_count")
        last = {name: getattr(values[-1], name) for name in PerceptionMetrics.model_fields if name != "trace_id"}
        return PerceptionMetrics(trace_id=self.trace_id, **last).model_copy(update={
            **{key: sum(getattr(value, key) for value in values) for key in summed},
            "protected_error_missing_count": max(value.protected_error_missing_count for value in values)})

    def _usage_total(self, field):
        calls = [call for build in self.builds for call in build.model_calls]
        values = [getattr(call, field) for call in calls]
        return sum(values) if values and all(value is not None for value in values) else None

    @property
    def input_token_count(self):
        return self._usage_total("input_token_count")

    @property
    def output_token_count(self):
        return self._usage_total("output_token_count")


def perception_summary(payload):
    """The persisted turn summary, also used for the live trace window."""
    if not isinstance(payload, dict) or payload.get("builds") is None:
        return {}
    trace = PerceptionTurnTrace.model_validate(payload)
    metrics = trace.metrics
    result = metrics.model_dump() if metrics else {}
    failed = any(build.status == "failed" or build.model_calls and build.model_calls[-1].error_text for build in trace.builds)
    degraded = any(build.anchor_status == "raw_fallback" for build in trace.builds)
    result.update(status="failed" if failed else "degraded" if degraded or result.get("admission_missed_count") or result.get("admission_judge_failures") or result.get("protected_error_missing_count") else "ok",
        build_count=len(trace.builds), input_token_count=trace.input_token_count, output_token_count=trace.output_token_count)
    result["cache_hit_rate"] = cache_hit_rate(
        (call.input_token_count, call.cached_input_tokens) for build in trace.builds for call in build.model_calls)
    projected = result.get("admission_projected_count", 0)
    result["readback_miss_rate"] = result.get("admission_missed_count", 0) / projected if projected else None
    calls = [call for build in trace.builds for call in build.auxiliary_calls if call.purpose == "anchor"]
    for key, field in (("anchor_input_tokens", "input_token_count"), ("anchor_output_tokens", "output_token_count")):
        values = [getattr(call, field) for call in calls]
        result[key] = sum(values) if values and all(value is not None for value in values) else None
    return result
