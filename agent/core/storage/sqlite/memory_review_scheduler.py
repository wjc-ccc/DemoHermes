"""用原始轮次的待安排标记攒批；不复制一张轮次队列表。"""
from __future__ import annotations
import threading
import uuid
from .codec import dumps, milliseconds
from .memory_jobs import enqueue_memory_job
from agent.types.memory.review_scheduler import MemoryScheduleConfig


class SqliteMemoryReviewScheduler:
    def __init__(self, database, *, config=None):
        self.db, self.config = database, config or MemoryScheduleConfig()
        self._busy = {}
        self._activity = {}
        self._lock = threading.Lock()

    def activity(self, scope_key, *, running, now=None):
        now = milliseconds() if now is None else now
        with self._lock:
            self._busy[scope_key] = max(
                0, self._busy.get(scope_key, 0) + (1 if running else -1)
            )
            self._activity[scope_key] = now

    def idle(self, scope_key, seconds, now):
        with self._lock:
            if self._busy.get(scope_key, 0):
                return False
            observed = self._activity.get(scope_key, 0)
        with self.db.read() as conn:
            latest = conn.execute(
                "SELECT coalesce(max(t.finished_at),0) FROM turns t JOIN sessions s USING(session_id) WHERE s.scope_key=?",
                (scope_key,),
            ).fetchone()[0]
        return now - max(observed, latest) >= int(seconds * 1000)

    def record_turn(self, conn, scope_key, *, status):
        if self.config.automatic and status == "completed":
            count = conn.execute(
                "SELECT count(*) FROM turns t JOIN sessions s USING(session_id) WHERE s.scope_key=? AND t.memory_pending=1",
                (scope_key,),
            ).fetchone()[0]
            if count >= self.config.batch_turns:
                self.flush_scope(conn, scope_key, trigger_type="cadence")

    def flush_scope(self, conn, scope_key, *, trigger_type="flush"):
        rows = conn.execute(
            "SELECT t.turn_id FROM turns t JOIN sessions s USING(session_id) WHERE s.scope_key=? AND t.memory_pending=1 ORDER BY t.finished_at,t.turn_id",
            (scope_key,),
        ).fetchall()
        if not rows:
            return None
        turn_ids = [row[0] for row in rows]
        identity = str(
            uuid.uuid5(uuid.NAMESPACE_URL, dumps(["extract", scope_key, turn_ids]))
        )
        job, _ = enqueue_memory_job(
            conn,
            scope_key=scope_key,
            job_type="extract",
            identity=identity,
            input={"trigger": trigger_type, "turn_ids": turn_ids},
        )
        conn.executemany(
            "UPDATE turns SET memory_pending=0 WHERE turn_id=?",
            ((value,) for value in turn_ids),
        )
        return job

    def flush_due(self, *, now=None):
        if not self.config.automatic:
            return 0
        now = milliseconds() if now is None else now
        with self.db.read() as conn:
            scopes = [
                row[0]
                for row in conn.execute(
                    "SELECT DISTINCT s.scope_key FROM turns t JOIN sessions s USING(session_id) WHERE t.memory_pending=1"
                )
            ]
        scopes = [
            scope for scope in scopes if self.idle(scope, self.config.idle_seconds, now)
        ]
        with self.db.write() as conn:
            return sum(
                self.flush_scope(conn, scope, trigger_type="idle") is not None
                for scope in scopes
            )

    def flush_all(self):
        with self.db.write() as conn:
            scopes = [
                row[0]
                for row in conn.execute(
                    "SELECT DISTINCT s.scope_key FROM turns t JOIN sessions s USING(session_id) WHERE t.memory_pending=1"
                )
            ]
            return sum(
                self.flush_scope(conn, scope, trigger_type="shutdown") is not None
                for scope in scopes
            )
