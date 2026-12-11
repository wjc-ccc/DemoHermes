"""空闲时评判实际曝光；每张卡的一次使用独立提交任务结果。"""
from __future__ import annotations
import json
import logging
import re
import threading
import time
from dataclasses import asdict
from agent.types.memory.feedback import MemoryUsageRequestItem
from agent.types.memory.review_worker import MemoryReviewConfig
from agent.types.memory.reflection import MemoryReflectionConfig
from agent.types.memory.claim_evidence import MemoryEvidenceConfig
from .memory_claim_evidence import substantive_outcome
from .memory_experience_judge import ExperienceJudgeError, card_view

logger = logging.getLogger(__name__)


class MemoryReflection:
    def __init__(self, storage, judge, config, *, clock=time.time, review_config=None, reflection_config=None, evidence_config=None):
        self._storage, self._judge, self._config = storage, judge, config
        self.evidence_config = evidence_config or MemoryEvidenceConfig()
        self.reflection_config = reflection_config or MemoryReflectionConfig()
        self._clock = clock
        self._review = review_config or MemoryReviewConfig()

    def run_once(self):
        if (
            not self._config.enabled
            or self._judge is None
            or not getattr(self._judge, "is_usable", True)
        ):
            return False
        jobs = self._storage.memory_jobs
        scheduler = self._storage.review_scheduler
        eligible = lambda scope, now: scheduler.idle(
            scope, scheduler.config.reflection_idle_seconds, now
        )
        selected = []
        for _ in range(self._config.judge_batch_size):
            job = jobs.claim(
                job_type="reflection", now=int(self._clock() * 1000), eligible=eligible
            )
            if job is None:
                break
            selected.append(job)
        if not selected:
            return False
        stop = threading.Event()

        def renew():
            while not stop.wait(self._review.lease_seconds * self._review.renewal_ratio):
                for job in selected:
                    try:
                        jobs.renew(job, now=int(self._clock() * 1000))
                    except Exception:
                        pass

        thread = threading.Thread(target=renew, daemon=True)
        thread.start()
        try:
            requests = [self._request(job) for job in selected]
            from agent.types.memory.trace import MemoryRun, MemoryStep
            from .memory_trace import MemoryRecorder, record_model_call
            from agent.core.storage.sqlite.memory_trace_store import amend_run
            from agent.core.storage.sqlite.memory_jobs import attempt_run_id, require_memory_claim
            for job, request in zip(selected, requests):
                with self._storage.db.write() as conn:
                    require_memory_claim(conn, job, int(self._clock()*1000))
                    moment = int(self._clock()*1000)
                    amend_run(conn, attempt_run_id(job), steps=(MemoryStep(name="reflection.evidence",
                        started_at=moment, finished_at=moment, duration_ms=0, status="succeeded",
                        inputs=asdict(request), source_refs=("card:" + request.card_id,), turn_ids=(request.turn_id,)),))
            calls = [request for request in requests if request.evidence]
            def record_call(call, job_ids):
                participants = [job for job in selected if job.job_id in job_ids]
                recorder = MemoryRecorder(MemoryRun(scope_key=participants[0].scope_key, name="jev.request",
                    started_at=int(call.started_at*1000), job_ids=tuple(job_ids), inputs={"shared_call": True}))
                with recorder.activate():
                    record_model_call(call)
                run = recorder.finish(status="failed" if call.error else "succeeded", error=call.error,
                    finished_at=int(call.finished_at*1000))
                self._storage.memory_traces.put(run, turn_ids=tuple(job.input["turn_id"] for job in participants))
                for job in participants:
                    with self._storage.db.write() as conn:
                        require_memory_claim(conn, job, int(self._clock()*1000))
                        previous = self._storage.memory_traces.get(attempt_run_id(job))
                        amend_run(conn, attempt_run_id(job), outputs={"call_run_ids": [
                            *previous.outputs.get("call_run_ids", []), run.run_id]})

            options = {"on_call": record_call} if getattr(self._judge, "supports_call_trace", False) else {}
            results = self._judge.judge_usage(calls, **options) if calls else []
            by_id = {result.job_id: result.as_dict() for result in results}
            if len(by_id) != len(results) or set(by_id) != {
                request.job_id for request in calls
            }:
                raise ExperienceJudgeError("invalid_job_mapping")
            for job, request in zip(selected, requests):
                value = by_id.get(
                    job.job_id,
                    dict(
                        adopted="unknown",
                        effect="unknown",
                        reason="no_subsequent_evidence",
                        evidence_refs=[],
                    ),
                )
                judgment, refs = _validated_judgment(value, request, config=self.reflection_config, evidence_config=self.evidence_config)
                jobs.complete_reflection(
                    job,
                    {**judgment, "evidence_refs": refs},
                    now=int(self._clock() * 1000),
                )
        except Exception as exc:
            for job in selected:
                try:
                    if jobs.get(job.job_id).status == "completed":
                        continue
                    jobs.fail(
                        job,
                        f"{type(exc).__name__}: {exc}",
                        available_at=int(
                            (self._clock() + self._review.backoff_seconds) * 1000
                        ),
                        max_attempts=self._review.max_attempts,
                        now=int(self._clock() * 1000),
                    )
                except Exception:
                    logger.exception("反馈任务领取已失效")
        finally:
            stop.set()
            thread.join()
        return True

    def _request(self, job):
        data = job.input
        turn = self._storage.executions.get_record(data["turn_id"])
        session = self._storage.sessions.get_session(turn.session_id) if turn is not None else None
        if session is None:
            raise LookupError("曝光会话缺失")
        if turn.session_id != session.session_id or session.scope_key != job.scope_key:
            raise ValueError("曝光来源身份不一致")
        first, cutoff = data["first_iteration"], data["after_seq"]
        evidence = []
        before = []
        for tool in session.tool_calls:
            if tool.turn_id != turn.turn_id:
                continue
            assistant = session.assistant_for(tool.tool_call_id)
            iteration = assistant.iteration if assistant is not None else None
            if not isinstance(iteration, int) or assistant is None:
                continue
            action = dict(
                kind="action",
                reference="tool:" + tool.tool_call_id,
                name=tool.tool_name,
                arguments=dict(tool.arguments_json or {}),
                status=tool.status,
            )
            if iteration < first or assistant.seq_id <= cutoff:
                before.append(action)
                continue
            evidence.extend(
                (
                    action,
                    dict(
                        kind="outcome",
                        reference=action["reference"],
                        status=tool.status,
                        text=tool.text or tool.error_text or "",
                    ),
                )
            )
        for message in session.messages:
            if message.turn_id != turn.turn_id or message.role != "assistant" or message.status == "failed":
                continue
            identity = message.message_id
            if (
                message.seq_id > cutoff
                and (message.iteration or 0) >= first
                and message.content_text
            ):
                evidence.append(
                    dict(
                        kind="answer",
                        reference="message:" + identity,
                        text=message.content_text,
                    )
                )
        card = dict(
            card_id=data["card_id"],
            revision=data["card_revision"],
            content=data["visible_content"],
            scope_key=job.scope_key,
        )
        compact, prior, complete = _bounded_evidence(
            evidence, before, card, config=self.reflection_config
        )
        goal = next(message.content_text for message in session.messages if message.message_id == turn.user_message_id)
        if len(goal) > self.reflection_config.goal_chars:
            goal = goal[:self.reflection_config.goal_chars]
            complete = False
        return MemoryUsageRequestItem(
            job.job_id,
            data["card_id"],
            data["card_revision"],
            turn.turn_id,
            data["model_key"],
            card,
            goal,
            tuple(compact),
            tuple(prior),
            complete,
        )


def _validated_judgment(value, request, *, config=None, evidence_config=None):
    config = config or MemoryReflectionConfig()
    adopted, effect = value.get("adopted", "unknown"), value.get("effect", "unknown")
    if adopted not in {"yes", "no", "unknown"} or effect not in {
        "helpful",
        "harmful",
        "neutral",
        "unknown",
    }:
        raise ExperienceJudgeError("invalid_labels")
    allowed = {e["reference"] for e in request.evidence} if request else set()
    refs = tuple(dict.fromkeys(value.get("evidence_refs") or ()))
    if any(not isinstance(ref, str) or ref not in allowed for ref in refs):
        raise ExperienceJudgeError("invalid_evidence_reference")
    actions = (
        {
            e["reference"]
            for e in request.evidence
            if e.get("kind") in {"action", "answer"}
        }
        if request
        else set()
    )
    outcomes = (
        {
            e["reference"]
            for e in request.evidence
            if e.get("kind") == "outcome"
            and substantive_outcome(str(e.get("text") or ""), config=evidence_config)
        }
        if request
        else set()
    )
    if adopted == "yes" and not actions.intersection(refs):
        adopted = "unknown"
    if (
        adopted != "yes"
        or not outcomes.intersection(refs)
        or request is None
        or not request.evidence_complete
    ):
        effect = "unknown"
    return {
        "adopted": adopted,
        "effect": effect,
        "reason": str(value.get("reason") or "observational_judgment")[:config.reason_chars],
    }, refs


def _bounded_evidence(evidence, before, card, *, config=None):
    config = config or MemoryReflectionConfig()
    terms = tuple(str(v) for v in (card.get("keywords") or ()))
    complete = True
    compact = []
    for entry in evidence:
        current = dict(entry)
        for field in ("text", "arguments"):
            value = current.get(field)
            if value is None:
                continue
            text = (
                json.dumps(value, ensure_ascii=False)
                if isinstance(value, (dict, list))
                else str(value)
            )
            if len(text) > config.evidence_chars:
                current[field] = {
                    "excerpts": _excerpts(text, terms, config=config),
                    "total_chars": len(text),
                    "omitted": True,
                }
                complete = False
        compact.append(current)
    # Character excerpts above are source presentation, not token measurements.
    earlier = [dict(reference=entry["reference"], kind="action", name=entry["name"],
                    arguments=entry.get("arguments")) for entry in (before[-config.prior_actions:] if config.prior_actions else ())]
    return compact, earlier, complete


def _excerpts(text, terms, *, config=None):
    config = config or MemoryReflectionConfig()
    spans = [(0, min(config.head_chars, len(text))), (max(0, len(text) - config.tail_chars), len(text))]
    for term in terms[:config.terms]:
        match = re.search(re.escape(term), text, re.IGNORECASE) if term else None
        if match:
            spans.append(
                (max(0, match.start() - config.before_match_chars), min(len(text), match.end() + config.after_match_chars))
            )
    merged = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return [{"offset": start, "text": text[start:end]} for start, end in merged]
