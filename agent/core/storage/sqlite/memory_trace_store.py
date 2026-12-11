"""Transactional execution evidence and verified many-to-many turn attribution."""
from __future__ import annotations
import json
from agent.types.memory.trace import MemoryRun, MemoryTrace, trace_identity
from .codec import dumps
from .errors import AuditConflictError, IntegrityError


def get_run(conn, run_id):
    row = conn.execute("SELECT run_json FROM memory_runs WHERE run_id=?", (run_id,)).fetchone()
    return MemoryRun.model_validate_json(row[0]) if row else None


def ensure_trace(conn, turn_id, scope_key):
    row = conn.execute("SELECT t.session_id,t.started_at,t.finished_at,t.status,s.scope_key "
        "FROM turns t JOIN sessions s USING(session_id) WHERE t.turn_id=?", (turn_id,)).fetchone()
    if row is None:
        return None
    if row[4] != scope_key:
        raise IntegrityError("Memory execution source belongs to another identity")
    trace = MemoryTrace(trace_id=trace_identity("memory-trace", turn_id), turn_id=turn_id,
        session_id=row[0], scope_key=scope_key, started_at=row[1], finished_at=row[2], status=row[3])
    conn.execute("INSERT OR IGNORE INTO memory_traces VALUES (?,?,?,?,?,?,?)",
        tuple(trace.model_dump().values()))
    return trace.trace_id


def put_run(conn, run, *, turn_ids=(), source_refs=()):
    run = MemoryRun.model_validate(run.model_dump())
    links = []
    for turn_id in dict.fromkeys(turn_ids):
        scope_key = run.scope_key
        if run.inputs.get("shared_call"):
            # A batched provider call may serve several identities. Its record contains
            # call metadata only; each job keeps its own input/evaluation evidence.
            scope = conn.execute("SELECT s.scope_key FROM turns t JOIN sessions s USING(session_id) WHERE t.turn_id=?",
                (turn_id,)).fetchone()
            job_scope = scope and any(conn.execute("SELECT 1 FROM memory_jobs WHERE job_id=? AND scope_key=?",
                    (job_id, scope[0])).fetchone() for job_id in run.job_ids)
            card_scope = scope and any(ref.startswith("card:") and conn.execute(
                "SELECT 1 FROM memory_cards WHERE card_id=? AND scope_key=?", (ref.partition(":")[2], scope[0])).fetchone()
                for ref in run.inputs.get("source_refs", ()))
            if job_scope or card_scope:
                scope_key = scope[0]
        trace_id = ensure_trace(conn, turn_id, scope_key)
        if trace_id:
            links.append((trace_id, run.run_id, dumps(tuple(dict.fromkeys(source_refs)))))
    previous = get_run(conn, run.run_id)
    if previous is not None and previous != run:
        if previous.status != "running" or (previous.scope_key, previous.name, previous.started_at, previous.job_ids) != (
                run.scope_key, run.name, run.started_at, run.job_ids):
            raise AuditConflictError("Memory run payload conflict: " + run.run_id)
        old_steps = {s.step_id: s for s in previous.steps}
        new_steps = {s.step_id: s for s in run.steps}
        for step_id, old in old_steps.items():
            current = new_steps.get(step_id)
            if current is None or old.status != "running" and current != old:
                raise AuditConflictError("Memory step payload conflict: " + step_id)
    conn.execute("INSERT INTO memory_runs VALUES (?,?,?,?,?,?,?) ON CONFLICT(run_id) DO UPDATE SET "
        "finished_at=excluded.finished_at,status=excluded.status,run_json=excluded.run_json",
        (run.run_id, run.scope_key, run.name, run.started_at, run.finished_at, run.status, run.model_dump_json()))
    for trace_id, run_id, refs in links:
        existing = conn.execute("SELECT source_refs_json FROM memory_trace_run_links WHERE trace_id=? AND run_id=?",
            (trace_id, run_id)).fetchone()
        merged = tuple(dict.fromkeys((*json.loads(existing[0]), *json.loads(refs)))) if existing else json.loads(refs)
        conn.execute("INSERT INTO memory_trace_run_links VALUES (?,?,?) ON CONFLICT(trace_id,run_id) "
            "DO UPDATE SET source_refs_json=excluded.source_refs_json", (trace_id, run_id, dumps(merged)))


def amend_run(conn, run_id, *, steps=(), outputs=None, status=None, finished_at=None, error=None):
    previous = get_run(conn, run_id)
    if previous is None:
        raise IntegrityError("Memory run has not started: " + run_id)
    updated = previous.model_copy(update=dict(steps=(*previous.steps, *steps),
        outputs={**previous.outputs, **(outputs or {})}, status=status or previous.status,
        finished_at=finished_at if finished_at is not None else previous.finished_at,
        error=error if error is not None else previous.error))
    put_run(conn, MemoryRun.model_validate(updated.model_dump()))
    return updated


class SqliteMemoryTraceStore:
    def __init__(self, db):
        self.db = db

    def put(self, run, *, turn_ids=(), source_refs=()):
        with self.db.write() as conn:
            put_run(conn, run, turn_ids=turn_ids, source_refs=source_refs)

    def get(self, identity):
        with self.db.read() as conn:
            return get_run(conn, identity)

    def record_job(self, job, run, *, now):
        from .memory_jobs import require_memory_claim, attempt_run_id
        from .errors import LeaseLostError
        with self.db.write() as conn:
            if run.run_id != attempt_run_id(job) or run.scope_key != job.scope_key:
                raise IntegrityError("Memory recorder does not belong to claimed attempt")
            try:
                require_memory_claim(conn, job, now)
            except LeaseLostError:
                previous = get_run(conn, run.run_id)
                physical = [step for step in run.steps if step.outputs.get("call_id")]
                if not physical:
                    raise  # Do not start another provider request with an expired claim.
                if previous and previous.status == "running":
                    amend_run(conn, run.run_id, status="abandoned", error="lease_expired")
                known = {s.step_id for s in previous.steps} if previous else set()
                for step in physical:
                    if step.step_id in known:
                        continue
                    # Preserve the late physical response without changing the attempt's
                    # terminal outcome, any card, or the successor's lease/result.
                    late = MemoryRun(run_id=trace_identity("memory-late-call",step.step_id), scope_key=job.scope_key,
                        name="provider.late_response", job_ids=(job.job_id,), started_at=step.started_at,
                        finished_at=step.finished_at, status=step.status, error=step.error,
                        inputs={"attempt_run_id": run.run_id}, steps=(step.model_copy(update={"parent_step_id": None}),))
                    turns=job.input.get("turn_ids") or ([job.input["turn_id"]] if job.input.get("turn_id") else [])
                    put_run(conn,late,turn_ids=turns)
                return
            put_run(conn, run)

    def list(self, *, turn_id=None, job_id=None, card_id=None, limit=None, offset=0):
        limit = self.db.config.list_limit if limit is None else limit
        where, args = [], []
        if turn_id:
            where.append("EXISTS (SELECT 1 FROM memory_trace_run_links l JOIN memory_traces t USING(trace_id) WHERE l.run_id=r.run_id AND t.turn_id=?)")
            args.append(turn_id)
        if job_id:
            where.append("EXISTS (SELECT 1 FROM json_each(r.run_json,'$.job_ids') WHERE value=?)")
            args.append(job_id)
        if card_id:
            where.append("EXISTS (SELECT 1 FROM json_tree(r.run_json) WHERE type='text' AND "
                "((key IN ('source_ref','reference') OR replace(path,char(34),'') LIKE '%.source_refs' OR replace(path,char(34),'') LIKE '%.evidence_refs') AND value=? "
                "OR key='card_id' AND value=?))")
            identity=card_id.removeprefix('card:')
            args.extend(("card:"+identity,identity))
        with self.db.read() as conn:
            rows = conn.execute("SELECT run_json FROM memory_runs r"
                + (" WHERE " + " AND ".join(where) if where else "")
                + " ORDER BY started_at DESC,run_id DESC LIMIT ? OFFSET ?",
                (*args, min(self.db.config.max_job_list_limit, max(1, limit)), max(0, offset))).fetchall()
            return tuple(MemoryRun.model_validate_json(row[0]) for row in rows)
