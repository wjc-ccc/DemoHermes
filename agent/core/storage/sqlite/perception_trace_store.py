"""One row owns the frontend summary, build/call details and actual request snapshots."""
import json

from agent.types.perception.result import PerceptionMetrics
from agent.types.perception.trace import PerceptionTurnTrace, perception_summary
from .errors import AuditConflictError

SUMMARY_COLUMNS = (
    "status", "build_count", *(name for name in PerceptionMetrics.model_fields if name != "trace_id"),
    "input_token_count", "output_token_count", "cache_hit_rate", "readback_miss_rate",
    "anchor_input_tokens", "anchor_output_tokens",
)
CONTEXT_FIELDS = (
    "turn_id", "iteration", "purpose", "attempt", "provider", "model", "started_at", "finished_at",
    "status", "error_text", "format", "payload",
)


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def load_perception(conn, turn_id):
    return load_perception_map(conn, (turn_id,)).get(turn_id)


def load_perception_map(conn, turn_ids):
    identities = tuple(turn_ids)
    if not identities:
        return {}
    marks = ",".join("?" for _ in identities)
    return {
        turn_id: PerceptionTurnTrace(trace_id=trace_id, builds=json.loads(builds))
        for turn_id, trace_id, builds in conn.execute(
            "SELECT turn_id,trace_id,builds_json FROM perception_traces "
            f"WHERE turn_id IN ({marks}) AND build_count>0 AND session_id IS NOT NULL", identities,
        )
    }


def insert_perception(conn, turn_id, trace):
    existing = load_perception(conn, turn_id)
    if existing is not None:
        if trace is None or existing.model_dump() != trace.model_dump():
            raise AuditConflictError("感知轨迹已存在且内容不同")
        return
    turn = conn.execute("SELECT session_id,finished_at FROM turns WHERE turn_id=?", (turn_id,)).fetchone()
    if trace is None or not trace.builds:
        if turn:
            conn.execute("UPDATE perception_traces SET session_id=?,created_at=? WHERE turn_id=?", (*turn, turn_id))
        return
    if trace.trace_id != turn_id:
        raise AuditConflictError("感知轨迹属于其他轮次")
    if turn is None:
        raise AuditConflictError("感知轨迹的轮次尚未提交")
    summary = perception_summary(trace.model_dump(mode="json"))
    columns = ("trace_id", "session_id", "turn_id", "created_at", *SUMMARY_COLUMNS, "builds_json")
    values = (trace.trace_id, *turn[:1], turn_id, turn[1],
        *(summary.get(name) for name in SUMMARY_COLUMNS), _json(trace.model_dump(mode="json")["builds"]))
    updates = ",".join(f"{name}=excluded.{name}" for name in columns if name not in {"trace_id", "turn_id"})
    conn.execute(f"INSERT INTO perception_traces ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)}) "
        f"ON CONFLICT(turn_id) DO UPDATE SET {updates}", values)


def put_request_context(conn, context):
    saved = {name: context.get(name) for name in CONTEXT_FIELDS}
    turn_id = saved["turn_id"]
    row = conn.execute("SELECT request_contexts_json FROM perception_traces WHERE turn_id=?", (turn_id,)).fetchone()
    contexts = json.loads(row[0]) if row else []
    identity = tuple(saved[name] for name in ("iteration", "purpose", "attempt"))
    for previous in contexts:
        if tuple(previous[name] for name in ("iteration", "purpose", "attempt")) == identity:
            if previous != saved:
                raise AuditConflictError("Model request context already exists with different content")
            return
    contexts.append(saved)
    conn.execute("INSERT INTO perception_traces (trace_id,turn_id,created_at,request_contexts_json) VALUES (?,?,?,?) "
        "ON CONFLICT(turn_id) DO UPDATE SET request_contexts_json=excluded.request_contexts_json",
        (turn_id, turn_id, saved["finished_at"], _json(contexts)))


class SqlitePerceptionTraceStore:
    """Request capture updates the same row that turn commit completes."""
    def __init__(self, database):
        self.db = database

    def put(self, context):
        with self.db.write() as conn:
            put_request_context(conn, context)

    def get(self, turn_id, iteration, purpose, attempt):
        with self.db.read() as conn:
            row = conn.execute("SELECT c.value FROM perception_traces t,json_each(t.request_contexts_json) c "
                "WHERE t.turn_id=? AND json_extract(c.value,'$.iteration')=? "
                "AND json_extract(c.value,'$.purpose')=? AND json_extract(c.value,'$.attempt')=?",
                (turn_id, iteration, purpose, attempt)).fetchone()
        return json.loads(row[0]) if row else None
