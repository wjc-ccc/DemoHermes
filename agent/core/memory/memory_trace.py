"""A small recorder interface for real Memory operations and immutable request evidence."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
import threading
import time
import uuid
from agent.types.memory.trace import MemoryRun, MemoryStep, now_ms, trace_identity

_current = ContextVar("memory_execution_recorder", default=None)
_parent = ContextVar("memory_execution_parent", default=None)


def current_recorder():
    return _current.get()


def content_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(part.get("text", "") for part in content
            if isinstance(part, dict) and isinstance(part.get("text"), str))
    return ""


class MemoryRecorder:
    def __init__(self, run, *, on_change=None):
        self.run = run
        self._steps = list(run.steps)
        self._lock = threading.RLock()
        self._timers = {}
        self._on_change = on_change
        self._closed = False

    @contextmanager
    def activate(self):
        token = _current.set(self)
        parent = _parent.set(None)
        try:
            yield self
        finally:
            _parent.reset(parent)
            _current.reset(token)

    def snapshot(self):
        with self._lock:
            return self.run.model_copy(update={"steps": tuple(self._steps)}, deep=True)

    def _changed(self):
        if self._on_change:
            self._on_change(self.snapshot())

    def begin(self, name, *, inputs=None, source_refs=(), turn_ids=(), parent_step_id=None):
        with self._lock:
            step = MemoryStep(name=name, inputs=deepcopy(inputs or {}), source_refs=tuple(source_refs),
                turn_ids=tuple(turn_ids), parent_step_id=parent_step_id or _parent.get())
            if not self._closed:
                self._timers[step.step_id] = time.perf_counter()
                self._steps.append(step)
                self._changed()
            return step.step_id

    def end(self, step_id, *, outputs=None, status="succeeded", error=None):
        with self._lock:
            if self._closed:
                return
            finished = now_ms()
            for index, step in enumerate(self._steps):
                if step.step_id == step_id:
                    timer = self._timers.pop(step_id, None)
                    self._steps[index] = step.model_copy(update=dict(outputs={**step.outputs, **deepcopy(outputs or {})}, status=status,
                        error=error, finished_at=finished,
                        duration_ms=max(0,int((time.perf_counter()-timer)*1000)) if timer is not None else None))
                    self._changed()
                    return

    def annotate(self, **outputs):
        with self._lock:
            if self._closed:
                return
            for index, step in enumerate(self._steps):
                if step.step_id == _parent.get():
                    self._steps[index] = step.model_copy(update={"outputs": {**step.outputs, **deepcopy(outputs)}})
                    self._changed()
                    break

    def finish(self, *, status, error=None, finished_at=None, outputs=None):
        with self._lock:
            if self._closed:
                return self.snapshot()
            self._steps = [step.model_copy(update={"status": "interrupted", "error": "operation_did_not_finish"})
                if step.status == "running" else step for step in self._steps]
            self.run = self.run.model_copy(update=dict(status=status, error=error,
                finished_at=finished_at if finished_at is not None else now_ms(),
                outputs={**self.run.outputs, **(outputs or {})}))
            self._closed = True
            return self.snapshot()


@contextmanager
def trace_operation(name, *, inputs=None, source_refs=(), turn_ids=()):
    recorder = _current.get()
    evidence = {"outputs": {}, "status": "succeeded"}
    if recorder is None:
        yield evidence
        return
    step_id = recorder.begin(name, inputs=inputs, source_refs=source_refs, turn_ids=turn_ids)
    token = _parent.set(step_id)
    try:
        yield evidence
    except Exception as exc:
        evidence.update(status="failed", error=f"{type(exc).__name__}: {exc}")
        raise
    finally:
        _parent.reset(token)
        recorder.end(step_id, **evidence)


def trace_data(**outputs):
    recorder = _current.get()
    if recorder is not None:
        recorder.annotate(**outputs)


def model_call_step(call, *, call_id=None, parent_step_id=None, inputs=None):
    call_id = call_id or uuid.uuid4().hex
    return MemoryStep(step_id=call_id, name="provider.request", parent_step_id=parent_step_id,
        started_at=int(call.started_at*1000), finished_at=int(call.finished_at*1000),
        duration_ms=call.duration_ms, status="failed" if call.error else "succeeded", error=call.error,
        inputs=deepcopy(inputs or {}), outputs=dict(call_id=call_id, provider=call.provider,
            model=call.served_model or call.model, attempt=call.attempt, usage=deepcopy(call.usage) or None,
            finish_reason=call.finish_reason))


def record_model_call(call, *, inputs=None):
    """One physical background API attempt, including failure and unmodified usage."""
    recorder = _current.get()
    if recorder is None:
        return None
    step = model_call_step(call,parent_step_id=_parent.get(),inputs=inputs)
    with recorder._lock:
        if not recorder._closed:
            recorder._steps.append(step)
            recorder._changed()
    return step.step_id


class MemoryTurnTrace(MemoryRecorder):
    def __init__(self, *, scope_key, session_id, started_at=None):
        super().__init__(MemoryRun(scope_key=scope_key, name="memory.turn", started_at=started_at or now_ms(),
            inputs={"session_id": session_id}))
        self.turn_id = None

    def bind(self, turn_id, message):
        self.turn_id = turn_id
        self.run = self.run.model_copy(update={"run_id": trace_identity("memory-foreground", turn_id),
            "inputs": {**self.run.inputs, "turn_id": turn_id, "source_ref": "message:" + message.message_id}})

    def request(self, messages, *, iteration, attempt, snapshot, tool_calls, tool_fact_ids=None):
        injections = []
        def inject(reference, version, text, reason=None):
            if text:
                injections.append(dict(source_ref=reference, source_version=version, content=text,
                    char_count=len(text), reason=reason))
        if snapshot is not None:
            system = [content_text(message.get("content")) for message in messages if message.get("role") == "system"]
            manual = snapshot.render_manual()
            if any(manual in text for text in system):
                framework = manual
                for document, text in snapshot.document_sections():
                    inject(document.reference or "file:" + document.book.path, document.book.content_hash, text)
                    framework = framework.replace(text, "", 1)
                inject(None, None, framework, "memory_framework")
            users = [content_text(message.get("content")) for message in messages if message.get("role") == "user"]
            experience = snapshot.render_experience()
            if experience and users and experience in users[-1]:
                versions = {entry.reference: str(entry.revision) for entry in snapshot.experience_entries
                            if entry.card_id and entry.revision}
                framework = experience
                for entry in snapshot.experience_entries:
                    text = entry.render()
                    inject(entry.reference, versions.get(entry.reference), text)
                    framework = framework.replace(text, "", 1)
                inject(None, None, framework, "experience_framework")
        by_fact = {call.tool_call_id: call for call in tool_calls}
        tool_messages = [message for message in messages if message.get("role") == "tool"]
        for message, fact_id in zip(tool_messages, tool_fact_ids or ()):
            call = by_fact.get(fact_id)
            if call is not None and call.tool_name.startswith("memory_"):
                text = content_text(message.get("content"))
                inject("tool:" + call.tool_call_id, None, text,
                    "full_result" if text == call.text else "projected_result")
        step_id = self.begin("model.request", inputs=dict(iteration=iteration, attempt=attempt,
            call_ref=dict(turn_id=self.turn_id, iteration=iteration, attempt=attempt)))
        # This is evidence of inclusion in an attempted request, not confirmed exposure.
        with self._lock:
            index = next(i for i,s in enumerate(self._steps) if s.step_id == step_id)
            self._steps[index] = self._steps[index].model_copy(update={"outputs": dict(
                request_chars=sum(len(content_text(message.get("content"))) for message in messages),
                injections=injections)})
        return step_id

    def request_finished(self, step_id, *, error=None):
        step = next((s for s in self._steps if s.step_id == step_id), None)
        if step:
            self.end(step_id, outputs=step.outputs, status="failed" if error else "succeeded", error=error)
