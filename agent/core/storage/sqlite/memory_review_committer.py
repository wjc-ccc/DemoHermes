"""固定来源的提取结果和任务完成在同一事务提交。"""
from __future__ import annotations
from agent.types.memory.categories import UserCardKind, UserCardStatus
from agent.types.memory.trace import MemoryStep, trace_identity
from agent.core.memory.memory_trace import model_call_step
from agent.core.memory.memory_claim_evidence import explicit_user_statement
from .codec import milliseconds, dumps
from .memory_store import read_user_memory, query_user_memories, put_user_memory
from agent.types.memory.claim_evidence import MemoryEvidenceConfig
from .memory_jobs import read_memory_job, require_memory_claim, finish_memory_job
from .memory_trace_store import amend_run, get_run
from .memory_jobs import attempt_run_id
from .errors import IntegrityError, LeaseLostError


class SqliteMemoryReviewCommitter:
    def __init__(self, db, *, evidence_config=None):
        self.evidence_config = evidence_config or MemoryEvidenceConfig()
        self.db = db

    @staticmethod
    def _source_scope(conn, card, turn_ids):
        for ref in card.source_refs:
            if ref.source_type not in ("message", "tool_call"):
                raise IntegrityError("提取来源类型非法")
            table, column = (
                ("messages", "message_id")
                if ref.source_type == "message"
                else ("tool_calls", "tool_call_id")
            )
            row = conn.execute(
                "SELECT s.scope_key,x.turn_id FROM "
                + table
                + " x JOIN sessions s USING(session_id) WHERE x."
                + column
                + "=?",
                (ref.source_id,),
            ).fetchone()
            if row is None or row[0] != card.scope_key or row[1] not in turn_ids:
                raise IntegrityError("提取来源不属于当前身份或固定批次")

    def commit(self, job, result, *, now=None):
        now = milliseconds() if now is None else now
        with self.db.write() as conn:
            current = read_memory_job(conn, job.job_id)
            if current and current.status == "completed":
                if current.claim_token != job.claim_token:
                    raise LeaseLostError("提取任务领取凭证已失效")
                return
            require_memory_claim(conn, job, now)
            if current.job_type != "extract":
                raise IntegrityError("不是提取任务")
            recorded = get_run(conn,attempt_run_id(job))
            known={(step.started_at,step.outputs.get('attempt')) for step in recorded.steps if step.outputs.get('call_id')}
            missing_calls=tuple(model_call_step(call,call_id=trace_identity('memory-call',job.job_id,call.started_at,call.attempt))
                for call in result.model_calls if (int(call.started_at*1000),call.attempt) not in known)
            if missing_calls:
                amend_run(conn,attempt_run_id(job),steps=missing_calls)
            decisions = []

            def decision(source, status, item=None, reason=None, previous=None):
                references, turns = [], set()
                for ref in source.source_refs:
                    table, column, prefix = (("messages", "message_id", "message")
                        if ref.source_type == "message" else ("tool_calls", "tool_call_id", "tool"))
                    row = conn.execute("SELECT x.turn_id,s.scope_key FROM " + table
                        + " x JOIN sessions s USING(session_id) WHERE x." + column + "=?", (ref.source_id,)).fetchone()
                    if row and row[1] == job.scope_key and row[0] in job.input["turn_ids"]:
                        turns.add(row[0])
                        references.append(prefix + ":" + ref.source_id)
                if previous:
                    references.append("card:" + previous.card_id)
                references.extend("turn:" + identity for identity in sorted(turns))
                decisions.append(dict(turn_ids=sorted(turns), source_refs=references,
                    source_ref="card:" + item.card_id if item else None,
                    source_version=str(item.revision) if item else None, status=status, reason=reason,
                    proposal=source.model_dump(mode="json", exclude={"accepted", "validation_codes", "user_item"}),
                    previous=previous.model_dump(mode="json", exclude={"embedding"}) if previous else None,
                    saved=item.model_dump(mode="json", exclude={"embedding"}) if item else None))

            saved = []
            rejected = []
            replaced = []
            for proposal in result.candidates:
                if not proposal.accepted:
                    reason = ";".join(proposal.validation_codes) or "validation_rejected"
                    rejected.append(dict(proposal_id=proposal.proposal_id, reason=reason))
                    decision(proposal, "rejected", reason=reason)
                    continue
                item = proposal.user_item
                if item.scope_key != job.scope_key:
                    raise IntegrityError("卡片身份与任务不一致")
                self._source_scope(conn, item, job.input["turn_ids"])
                target = proposal.update_target
                reason = None
                if target:
                    previous = read_user_memory(
                        conn, target["card_id"], scope_key=job.scope_key
                    )
                    if (
                        previous is None
                        or previous.revision != target["revision"]
                        or previous.slot_key != item.slot_key
                        or previous.kind != item.kind
                        or previous.status is not UserCardStatus.ACTIVE
                    ):
                        reason = "stale_update_target"
                matches = query_user_memories(
                    conn,
                    "scope_key=? AND kind=? AND "
                    + ("slot_key=?" if item.slot_key else "payload_json=?")
                    + " ORDER BY updated_at DESC,card_id",
                    (
                        job.scope_key,
                        item.kind.value,
                        item.slot_key if item.slot_key else dumps(item.payload),
                    ),
                )
                incumbent = next(
                    (
                        c
                        for c in matches
                        if c.status in (UserCardStatus.ACTIVE, UserCardStatus.DISABLED)
                    ),
                    None,
                )
                deleted = next(
                    (c for c in matches if c.status is UserCardStatus.DELETED), None
                )
                if deleted:
                    source_times = [
                        conn.execute(
                            "SELECT created_at FROM messages WHERE message_id=?",
                            (ref.source_id,),
                        ).fetchone()[0]
                        for ref in item.source_refs
                        if ref.source_type == "message"
                    ]
                    if not source_times or max(source_times) <= milliseconds(
                        deleted.updated_at
                    ):
                        reason = "deleted_source_not_newer"
                if incumbent and incumbent.payload != item.payload:

                    def latest_source(card):
                        values = [
                            conn.execute(
                                "SELECT created_at FROM messages WHERE message_id=?",
                                (r.source_id,),
                            ).fetchone()
                            for r in card.source_refs
                            if r.source_type == "message"
                        ]
                        return max((v[0] for v in values if v), default=0)

                    if latest_source(item) < latest_source(incumbent):
                        reason = "older_source_cannot_correct"
                    user_text = "\n".join(
                        proposal.source_texts[ref.source_id]
                        for ref in proposal.source_refs
                        if ref.source_type == "message"
                    )
                    if not target or not explicit_user_statement(
                        user_text, item.kind.value
                    , config=self.evidence_config):
                        reason = "unconfirmed_correction"
                if reason:
                    rejected.append(
                        dict(proposal_id=proposal.proposal_id, reason=reason)
                    )
                    decision(proposal, "rejected", reason=reason, previous=incumbent)
                    continue
                if incumbent and incumbent.payload == item.payload:
                    refs = tuple(
                        {
                            (r.source_type, r.source_id): r
                            for r in (*incumbent.source_refs, *item.source_refs)
                        }.values()
                    )
                    words = tuple(dict.fromkeys((*incumbent.keywords, *item.keywords)))[
                        :8
                    ]
                    saved_item = put_user_memory(
                        conn,
                        incumbent.model_copy(
                            update={"source_refs": refs, "keywords": words}
                        ),
                        expected_revision=incumbent.revision,
                    )
                else:
                    if incumbent:
                        put_user_memory(
                            conn,
                            incumbent.model_copy(
                                update={"status": UserCardStatus.SUPERSEDED}
                            ),
                            expected_revision=incumbent.revision,
                        )
                        replaced.append(
                            {"old_id": incumbent.card_id, "new_id": item.card_id}
                        )
                    saved_item = put_user_memory(conn, item)
                saved.append(saved_item.card_id)
                decision(proposal, "updated" if incumbent and incumbent.payload == item.payload
                    else "replaced" if incumbent else "created", saved_item, previous=incumbent)
            for skipped in result.skipped:
                decision(skipped, "skipped", reason=skipped.reason)
            for issue in result.extraction_issues:
                decisions.append(dict(turn_ids=[], source_refs=[], status="rejected",
                    reason=issue.code + (":" + issue.detail if issue.detail else ""), issue=issue.model_dump(mode="json")))
            amend_run(conn, attempt_run_id(job), steps=(MemoryStep(name="memory.commit", started_at=now,
                finished_at=now, duration_ms=0, status="succeeded", outputs=dict(decisions=decisions,
                    validations=[dict(proposal_id=p.proposal_id, accepted=p.accepted, validation_codes=p.validation_codes)
                             for p in result.candidates])),))
            summary = {
                "card_ids": list(dict.fromkeys(saved)), "replaced": replaced,
                "rejected": rejected, "skipped": len(result.skipped),
            }
            finish_memory_job(conn, job, summary, now)

