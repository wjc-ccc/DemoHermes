"""Quality summaries only. Operational state belongs to the session or turn."""
from __future__ import annotations
from agent.types.observability import ObservabilityConfig
import threading
from collections import deque
from agent.types.perception.result import PerceptionMetrics, PerceptionResult
from agent.types.perception.trace import (ModelCallSnapshot, ModelCallSummary,
    PerceptionBuildSummary, PerceptionTraceSnapshot, PerceptionTurnTrace)


class PerceptionTrace:
    def __init__(self, window: int | None = None, *, config: ObservabilityConfig | None = None):
        self.config = config or ObservabilityConfig()
        window = self.config.trace_window if window is None else window
        if window < 1:
            raise ValueError("trace window must be positive")
        self._lock = threading.RLock()
        self._window: deque[str] = deque(maxlen=window)
        self._pending: dict[str, PerceptionTurnTrace] = {}
        self._completed: dict[str, PerceptionTurnTrace] = {}

    def _find(self, trace_id):
        return self._pending.get(trace_id) or self._completed.get(trace_id)

    def _put(self, turn):
        self._pending[turn.trace_id] = turn
        if turn.trace_id in self._window:
            self._window.remove(turn.trace_id)
        self._window.append(turn.trace_id)
        self._completed = {key: value for key, value in self._completed.items() if key in self._window}

    def _replace_build(self, trace_id, iteration, **changes):
        turn = self._find(trace_id)
        if turn is not None:
            self._put(turn.model_copy(update={"builds": tuple(
                build.model_copy(update=changes) if build.iteration == iteration else build for build in turn.builds)}))

    def record(self, result: PerceptionResult, *, iteration: int | None = None, records=()):
        with self._lock:
            identity = result.metrics.trace_id
            previous = self._find(identity)
            builds = previous.builds if previous else ()
            iteration = iteration or max((build.iteration for build in builds), default=0) + 1
            build = PerceptionBuildSummary(iteration=iteration, records=tuple(records), **result.metrics.model_dump())
            self._put(PerceptionTurnTrace(trace_id=identity, builds=tuple(sorted(
                (*[item for item in builds if item.iteration != iteration], build), key=lambda item: item.iteration))))

    def _record_calls(self, trace_id, iteration, calls):
        turn = self._find(trace_id) or PerceptionTurnTrace(trace_id=trace_id)
        iteration = iteration or max((build.iteration for build in turn.builds), default=1)
        build = next((build for build in turn.builds if build.iteration == iteration), None)
        if build is None:
            build = PerceptionBuildSummary(iteration=iteration)
            self._put(turn.model_copy(update={"builds": (*turn.builds, build)}))
        self._replace_build(trace_id, iteration, calls=(*build.calls, *(ModelCallSummary.from_call(call) for call in calls)))

    def record_model_call(self, trace_id, iteration, call: ModelCallSnapshot):
        with self._lock:
            self._record_calls(trace_id, iteration, (call,))

    def record_auxiliary(self, trace_id, iteration, calls):
        with self._lock:
            self._record_calls(trace_id, iteration, calls)

    def record_failure(self, trace_id, iteration, error, *, duration_ms=None):
        with self._lock:
            turn = self._find(trace_id) or PerceptionTurnTrace(trace_id=trace_id)
            previous = next((build for build in turn.builds if build.iteration == iteration), None)
            fields = {name: getattr(previous, name) for name in PerceptionMetrics.model_fields if name != "trace_id"} if previous else {}
            if duration_ms is not None:
                fields["build_duration_ms"] = duration_ms
            failed = PerceptionBuildSummary(iteration=iteration, status="failed", error_text=error,
                records=previous.records if previous else (),
                calls=previous.calls if previous else (), **fields)
            self._put(turn.model_copy(update={"builds": tuple(sorted(
                (*[build for build in turn.builds if build.iteration != iteration], failed), key=lambda build: build.iteration))}))

    def record_projection(self, trace_id, iteration, count):
        self._increment(trace_id, iteration, "admission_projected_count", count)

    def record_readback_miss(self, trace_id, iteration):
        self._increment(trace_id, iteration, "admission_missed_count", 1)

    def _increment(self, trace_id, iteration, field, count):
        with self._lock:
            turn = self._find(trace_id)
            build = next((build for build in turn.builds if build.iteration == iteration), None) if turn else None
            if build:
                self._replace_build(trace_id, iteration, **{field: getattr(build, field) + count})

    def finish(self, trace_id):
        with self._lock:
            turn = self._pending.pop(trace_id, None)
            if turn is not None and trace_id in self._window:
                self._completed[trace_id] = turn

    def snapshot(self):
        with self._lock:
            turns = [self._find(identity) for identity in self._window]
            turns = [turn for turn in turns if turn is not None]
            metrics = [turn.metrics for turn in turns if turn.metrics is not None]
            builds = [build for turn in turns for build in turn.builds]
            projected = sum(metric.admission_projected_count for metric in metrics)
            missed = sum(metric.admission_missed_count for metric in metrics)
            return PerceptionTraceSnapshot(n=len(turns), build_failures=sum(build.status == "failed" for build in builds),
                anchor_failures=sum(build.anchor_status == "raw_fallback" for build in builds),
                judge_failures=sum(metric.admission_judge_failures for metric in metrics),
                protected_error_missing_count=sum(metric.protected_error_missing_count for metric in metrics),
                projected_count=projected, readback_missed_count=missed,
                readback_miss_rate=missed / projected if projected else None)

    def latest(self):
        with self._lock:
            turn = self._find(self._window[-1]) if self._window else None
            return turn.model_copy(deep=True) if turn else None

    def get(self, trace_id):
        with self._lock:
            turn = self._find(trace_id)
            return turn.model_copy(deep=True) if turn else None
