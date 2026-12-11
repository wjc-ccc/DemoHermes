"""任务即判定明细；曝光、计数和完成标记在短事务内提交。"""
from __future__ import annotations
import json
import uuid
from agent.types.memory.jobs import MemoryJobItem
from agent.types.memory.categories import UserCardKind
from .codec import dumps, milliseconds
from .errors import LeaseLostError, IntegrityError
from .memory_store import read_user_memory
from agent.types.memory.experience import MemoryExperienceConfig
from agent.types.memory.review_worker import MemoryReviewConfig
from agent.types.memory.trace import MemoryRun, MemoryStep, trace_identity
from .memory_trace_store import put_run, amend_run, get_run

_FIELDS = "job_id,scope_key,job_type,status,input_json,result_json,attempt_count,available_at,claim_token,lease_expires_at,created_at,completed_at,last_error"


def attempt_run_id(job):
    return trace_identity("memory-attempt", job.job_id, job.attempt_count)


def start_attempt(conn, job, now):
    turns = job.input.get("turn_ids") or ([job.input["turn_id"]] if job.input.get("turn_id") else [])
    existing = [identity for identity in turns if conn.execute(
        "SELECT 1 FROM turns t JOIN sessions s USING(session_id) WHERE t.turn_id=? AND s.scope_key=?",
        (identity, job.scope_key)).fetchone()]
    put_run(conn, MemoryRun(run_id=attempt_run_id(job), scope_key=job.scope_key,
        name="memory." + job.job_type, started_at=now, job_ids=(job.job_id,),
        inputs=dict(job_input=job.input, attempt=job.attempt_count)),
        turn_ids=existing, source_refs=tuple("turn:" + identity for identity in existing))


def finish_attempt(conn, job, status, now, reason=None, outputs=None):
    run = get_run(conn, attempt_run_id(job))
    if run is not None and run.status == "running":
        amend_run(conn, run.run_id, status=status, finished_at=now, error=reason, outputs=outputs)


def read_memory_job(conn, identity):
    row = conn.execute(
        "SELECT " + _FIELDS + " FROM memory_jobs WHERE job_id=?", (identity,)
    ).fetchone()
    return (
        MemoryJobItem(
            *row[:4],
            json.loads(row[4]),
            json.loads(row[5]) if row[5] else None,
            *row[6:],
        )
        if row
        else None
    )


def enqueue_memory_job(
    conn, *, scope_key, job_type, input, identity, available_at=None, now=None
):
    existing = read_memory_job(conn, identity)
    if existing:
        if (existing.scope_key, existing.job_type) != (scope_key, job_type):
            raise IntegrityError("任务身份不一致")
        return existing, False
    now = milliseconds() if now is None else now
    conn.execute(
        "INSERT INTO memory_jobs(job_id,scope_key,job_type,status,input_json,available_at,created_at) "
        "VALUES (?,?,?,'pending',?,?,?)",
        (
            identity,
            scope_key,
            job_type,
            dumps(input),
            now if available_at is None else available_at,
            now,
        ),
    )
    return read_memory_job(conn, identity), True


def require_memory_claim(conn, job, now):
    current = read_memory_job(conn, job.job_id)
    if (
        current is None
        or current.status != "running"
        or not job.claim_token
        or current.claim_token != job.claim_token
        or current.lease_expires_at is None
        or current.lease_expires_at <= now
    ):
        raise LeaseLostError("记忆任务领取凭证已失效")
    return current


def finish_memory_job(conn, job, result, now, *, finish_trace=True):
    current = read_memory_job(conn, job.job_id)
    if (
        current is not None
        and current.status == "completed"
        and current.claim_token == job.claim_token
        and current.result == result
    ):
        return current
    require_memory_claim(conn, job, now)
    conn.execute(
        "UPDATE memory_jobs SET status='completed',result_json=?,completed_at=?,lease_expires_at=NULL,last_error=NULL WHERE job_id=?",
        (dumps(result), now, job.job_id),
    )
    if finish_trace:
        finish_attempt(conn, job, "succeeded", now, outputs={"result": result})
    return read_memory_job(conn, job.job_id)


class SqliteMemoryJobs:
    def __init__(self, db, *, config=None, clock=milliseconds, review_config=None, reflection_config=None):
        self.db, self.config, self.clock = db, config or MemoryExperienceConfig(), clock
        self.review_config = review_config or MemoryReviewConfig()
        from agent.types.memory.reflection import MemoryReflectionConfig
        self.reflection_config = reflection_config or MemoryReflectionConfig()
        self.model_key = None

    def get(self, identity):
        with self.db.read() as conn:
            return read_memory_job(conn, identity)

    def list(self, *, job_type=None, status=None, scope_key=None, limit=None, offset=0):
        limit = self.db.config.list_limit if limit is None else limit
        where, args = [], []
        for key, value in (
            ("job_type", job_type),
            ("status", status),
            ("scope_key", scope_key),
        ):
            if value is not None:
                where.append(key + "=?")
                args.append(value)
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT job_id FROM memory_jobs"
                + (" WHERE " + " AND ".join(where) if where else "")
                + " ORDER BY created_at,job_id LIMIT ? OFFSET ?",
                (*args, max(1, min(limit, self.db.config.max_job_list_limit)), max(0, offset)),
            ).fetchall()
            return tuple(read_memory_job(conn, r[0]) for r in rows)

    def claim(self, *, job_type, now=None, lease_ms=None, eligible=None):
        lease_ms = int(self.review_config.lease_seconds * 1000) if lease_ms is None else lease_ms
        now = self.clock() if now is None else now
        with self.db.write() as conn:
            expired = conn.execute("SELECT job_id FROM memory_jobs WHERE status='running' AND lease_expires_at<=?", (now,)).fetchall()
            for (identity,) in expired:
                stale = read_memory_job(conn, identity)
                run = get_run(conn, attempt_run_id(stale))
                if run is not None and run.status == "running":
                    amend_run(conn, run.run_id, status="abandoned", error="lease_expired")
            conn.execute(
                "UPDATE memory_jobs SET status='failed',last_error='领取过期且达到重试上限',lease_expires_at=NULL WHERE status='running' AND lease_expires_at<=? AND attempt_count>=?",
                (now, MemoryReviewConfig().max_attempts),
            )
            rows = conn.execute(
                "SELECT job_id,scope_key FROM memory_jobs WHERE job_type=? AND "
                "((status='pending' AND available_at<=?) OR (status='running' AND lease_expires_at<=?)) "
                "AND (?<>'extract' OR NOT EXISTS (SELECT 1 FROM memory_jobs earlier WHERE earlier.scope_key=memory_jobs.scope_key "
                "AND earlier.job_type='extract' AND earlier.status IN ('pending','running') AND earlier.rowid<memory_jobs.rowid)) "
                "ORDER BY created_at,job_id",
                (job_type, now, now, job_type),
            ).fetchall()
            for identity, scope_key in rows:
                if eligible is not None and not eligible(scope_key, now):
                    continue
                conn.execute(
                    "UPDATE memory_jobs SET status='running',attempt_count=attempt_count+1,claim_token=?,lease_expires_at=? WHERE job_id=?",
                    (str(uuid.uuid4()), now + lease_ms, identity),
                )
                claimed = read_memory_job(conn, identity)
                start_attempt(conn, claimed, now)
                return claimed
        return None

    def renew(self, job, *, lease_ms=None, now=None):
        lease_ms = int(self.review_config.lease_seconds * 1000) if lease_ms is None else lease_ms
        now = self.clock() if now is None else now
        with self.db.write() as conn:
            require_memory_claim(conn, job, now)
            conn.execute(
                "UPDATE memory_jobs SET lease_expires_at=? WHERE job_id=?",
                (now + lease_ms, job.job_id),
            )

    def complete(self, job, result, *, now=None):
        now = self.clock() if now is None else now
        with self.db.write() as conn:
            return finish_memory_job(conn, job, result, now)

    def fail(
        self, job, error, *, available_at=None, max_attempts=None, now=None, result=None
    ):
        max_attempts = self.review_config.max_attempts if max_attempts is None else max_attempts
        now = self.clock() if now is None else now
        with self.db.write() as conn:
            current = require_memory_claim(conn, job, now)
            conn.execute(
                "UPDATE memory_jobs SET status=?,available_at=?,last_error=?,lease_expires_at=NULL,result_json=? WHERE job_id=?",
                (
                    "failed" if current.attempt_count >= max_attempts else "pending",
                    available_at if available_at is not None else now + int(self.review_config.backoff_seconds * 1000),
                    str(error)[:self.review_config.error_detail_chars],
                    dumps(result) if result else None,
                    job.job_id,
                ),
            )
            finish_attempt(conn, job, "failed" if current.attempt_count >= max_attempts else "retryable_failed", now, str(error)[:self.review_config.error_detail_chars])

    def record_exposure(
        self,
        conn,
        *,
        scope,
        card_id,
        card_revision,
        turn_id,
        model_key,
        visible_content,
        first_iteration,
        after_seq,
    ):
        card = read_user_memory(conn, card_id, scope_key=scope.storage_key)
        turn = conn.execute(
            "SELECT s.scope_key FROM turns t JOIN sessions s USING(session_id) WHERE t.turn_id=?",
            (turn_id,),
        ).fetchone()
        if (
            card is None
            or card.kind is not UserCardKind.REUSABLE_EXPERIENCE
            or card_revision > card.revision
        ):
            return None
        if turn is None or turn[0] != scope.storage_key:
            raise IntegrityError("曝光轮次不属于当前身份")
        if (
            not isinstance(visible_content, str)
            or not visible_content
            or isinstance(first_iteration, bool)
            or not isinstance(first_iteration, int)
            or first_iteration < 1
            or isinstance(card_revision, bool)
            or not isinstance(card_revision, int)
            or card_revision < 1
            or isinstance(after_seq, bool)
            or not isinstance(after_seq, int)
        ):
            raise IntegrityError("缺少实际曝光边界")
        identity = str(
            uuid.uuid5(
                uuid.NAMESPACE_URL,
                dumps(
                    [
                        "reflection",
                        scope.storage_key,
                        card_id,
                        card_revision,
                        turn_id,
                        model_key,
                    ]
                ),
            )
        )
        job, inserted = enqueue_memory_job(
            conn,
            scope_key=scope.storage_key,
            job_type="reflection",
            identity=identity,
            input=dict(
                trigger="exposure",
                card_id=card_id,
                card_revision=card_revision,
                turn_id=turn_id,
                model_key=model_key,
                visible_content=visible_content,
                first_iteration=first_iteration,
                after_seq=after_seq,
            ),
        )
        if inserted:
            self._sync_counts(conn, card_id)
        return job.job_id

    def activate_model(self, model_key):
        self.model_key = model_key
        with self.db.write() as conn:
            for (identity,) in conn.execute(
                "SELECT card_id FROM memory_cards WHERE kind='reusable_experience'"
            ).fetchall():
                self._sync_counts(conn, identity)

    def _current_model(self, conn, card_id):
        if self.model_key is not None:
            return self.model_key
        row = conn.execute(
            "SELECT json_extract(input_json,'$.model_key') FROM memory_jobs WHERE job_type='reflection' "
            "AND json_extract(input_json,'$.card_id')=? ORDER BY created_at DESC,rowid DESC LIMIT 1",
            (card_id,),
        ).fetchone()
        return row[0] if row else ""

    def _sync_counts(self, conn, card_id, *, job=None, run_id=None):
        card = read_user_memory(conn, card_id)
        if card is None:
            return
        rows = conn.execute(
            "SELECT status,result_json FROM memory_jobs WHERE job_type='reflection' AND "
            "json_extract(input_json,'$.card_id')=? AND json_extract(input_json,'$.card_revision')=? AND "
            "json_extract(input_json,'$.model_key')=?",
            (card_id, card.revision, self._current_model(conn, card_id)),
        ).fetchall()
        counts = [len(rows), 0, 0, 0, 0]
        for status, raw in rows:
            if status != "completed":
                continue
            result = json.loads(raw)
            counts[1] += 1
            if result["adopted"] == "yes":
                counts[2] += 1
                counts[3] += result["effect"] == "helpful"
                counts[4] += result["effect"] == "harmful"
        maturity = (counts[3] - counts[4]) / (
            counts[3] + counts[4] + self.config.maturity_prior
        )
        status = card.status.value
        if status in ("active", "disabled"):
            status = (
                "disabled"
                if counts[3] + counts[4] >= self.config.minimum_decisive_count
                and maturity <= self.config.disable_maturity_threshold
                else "active"
            )
        conn.execute(
            "UPDATE memory_cards SET used_count=?,judge_count=?,effective_count=?,helpful_count=?,harmful_count=?,status=? WHERE card_id=?",
            (*counts, status, card_id),
        )
        if job is not None:
            current_revision = job.input["card_revision"] == card.revision
            current_model = job.input["model_key"] == self._current_model(conn, card_id)
            applied = current_revision and current_model
            moment = self.clock()
            amend_run(conn, run_id or attempt_run_id(job), steps=(MemoryStep(name="reflection.apply",
                started_at=moment, finished_at=moment, duration_ms=0,
                turn_ids=(job.input["turn_id"],), source_refs=("card:" + card_id,),
                status=("disabled" if status == "disabled" else "restored") if applied and status != card.status.value
                    else "updated" if applied else "ignored",
                inputs=dict(source_ref="card:" + card_id, source_version=str(job.input["card_revision"])),
                outputs=dict(reason=None if applied else "revision_mismatch" if not current_revision else "model_mismatch",
                    previous_status=card.status.value, current_status=status, counts=dict(zip(
                        ("used_count", "judge_count", "effective_count", "helpful_count", "harmful_count"), counts)))),))

    def unused_count(self, card, *, conn):
        return conn.execute(
            "SELECT count(*) FROM memory_jobs WHERE job_type='reflection' AND status='completed' "
            "AND json_extract(input_json,'$.card_id')=? AND json_extract(input_json,'$.card_revision')=? "
            "AND json_extract(input_json,'$.model_key')=? AND json_extract(result_json,'$.adopted')='no'",
            (card.card_id, card.revision, self._current_model(conn, card.card_id)),
        ).fetchone()[0]

    def _validated_result(self, conn, job, result):
        adopted, effect = result.get("adopted"), result.get("effect")
        if adopted not in ("yes", "no", "unknown") or effect not in (
            "helpful",
            "harmful",
            "neutral",
            "unknown",
        ):
            raise IntegrityError("JEV 标签非法")
        if adopted != "yes" and effect != "unknown":
            raise IntegrityError("未采纳不能确定收益")
        refs = tuple(dict.fromkeys(result.get("evidence_refs") or ()))
        if adopted == "yes" and not refs:
            raise IntegrityError("采用判定缺少证据")
        for reference in refs:
            prefix, _, identity = reference.partition(":")
            if prefix not in ("message", "tool") or not identity:
                raise IntegrityError("非法反馈来源")
            if prefix == "message":
                row = conn.execute(
                    "SELECT seq_id,role,iteration FROM messages WHERE message_id=? AND turn_id=?",
                    (identity, job.input["turn_id"]),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT a.seq_id,a.role,a.iteration FROM tool_calls c "
                    "JOIN messages tool ON tool.tool_call_id=c.tool_call_id AND tool.role='tool' "
                    "JOIN messages a ON a.session_id=tool.session_id AND a.role='assistant' "
                    "AND a.seq_id=(SELECT max(x.seq_id) FROM messages x WHERE x.session_id=tool.session_id "
                    "AND x.role='assistant' AND x.seq_id<tool.seq_id) "
                    "WHERE c.tool_call_id=? AND c.turn_id=?",
                    (identity, job.input["turn_id"]),
                ).fetchone()
            if not row:
                raise IntegrityError("反馈证据不在曝光轮次" if prefix == "message" else "动作没有真实的请求消息")
            sequence, role, iteration = row
            if prefix == "message" and role != "assistant":
                raise IntegrityError("反馈不能引用用户要求作为采用证据")
            iteration = iteration or 0
            if (
                sequence <= job.input["after_seq"]
                or iteration < job.input["first_iteration"]
            ):
                raise IntegrityError("不能引用曝光前的执行作为卡片效果")
        return dict(
            adopted=adopted,
            effect=effect,
            evidence_refs=list(refs),
            reason=str(result.get("reason") or "")[:self.reflection_config.reason_chars],
        )

    def complete_reflection(self, job, result, *, now=None):
        now = self.clock() if now is None else now
        with self.db.write() as conn:
            result = self._validated_result(conn, job, result)
            previous = read_memory_job(conn, job.job_id)
            if previous and previous.status == "completed" and previous.claim_token == job.claim_token and previous.result == result:
                return previous
            value = finish_memory_job(conn, job, result, now, finish_trace=False)
            self._sync_counts(conn, job.input["card_id"], job=job)
            finish_attempt(conn, job, "succeeded", now, outputs={"result": result})
            return value

    def rejudge(self, identity, result):
        with self.db.write() as conn:
            job = read_memory_job(conn, identity)
            if job is None or job.job_type != "reflection" or job.status != "completed":
                raise IntegrityError("只能复评已完成的使用任务")
            result = self._validated_result(conn, job, result)
            conn.execute(
                "UPDATE memory_jobs SET result_json=? WHERE job_id=?",
                (dumps(result), identity),
            )
            run = MemoryRun(scope_key=job.scope_key, name="memory.rejudge", job_ids=(job.job_id,),
                inputs=dict(previous_result=job.result, result=result, job_input=job.input))
            put_run(conn, run, turn_ids=(job.input["turn_id"],))
            self._sync_counts(conn, job.input["card_id"], job=job, run_id=run.run_id)
            amend_run(conn, run.run_id, status="succeeded", finished_at=self.clock(), outputs={"result": result})
