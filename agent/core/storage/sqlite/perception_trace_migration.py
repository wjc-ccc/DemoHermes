"""027: preserve all build, call and request evidence in one row per turn."""
import json

from agent.types.perception.trace import PerceptionTurnTrace
from .perception_trace_store import insert_perception, put_request_context


def migrate_perception_traces(conn):
    builds = {}
    cursor = conn.execute("SELECT * FROM perception_builds ORDER BY turn_id,iteration")
    names = [column[0] for column in cursor.description]
    for row in cursor:
        build = dict(zip(names, row))
        turn_id = build.pop("turn_id")
        build["calls"] = []
        builds.setdefault(turn_id, {})[build["iteration"]] = build
    cursor = conn.execute("SELECT * FROM perception_model_calls ORDER BY turn_id,iteration,purpose,attempt")
    names = [column[0] for column in cursor.description]
    call_count = 0
    for row in cursor:
        call = dict(zip(names, row))
        turn_id, iteration = call.pop("turn_id"), call.pop("iteration")
        builds[turn_id][iteration]["calls"].append(call)
        call_count += 1
    for turn_id, iterations in builds.items():
        insert_perception(conn, turn_id, PerceptionTurnTrace(trace_id=turn_id, builds=tuple(iterations.values())))
    cursor = conn.execute("SELECT * FROM model_request_contexts ORDER BY turn_id,iteration,purpose,attempt")
    names = [column[0] for column in cursor.description]
    context_count = 0
    for row in cursor:
        context = dict(zip(names, row))
        context["payload"] = json.loads(context.pop("payload_json"))
        put_request_context(conn, context)
        context_count += 1
    # Some attempted requests have no build or even no committed turn.
    conn.execute("UPDATE perception_traces SET session_id=(SELECT session_id FROM turns WHERE turns.turn_id=perception_traces.turn_id),"
        "created_at=coalesce((SELECT finished_at FROM turns WHERE turns.turn_id=perception_traces.turn_id),created_at)")
    actual = conn.execute("SELECT coalesce(sum(json_array_length(builds_json)),0),"
        "coalesce(sum(json_array_length(request_contexts_json)),0) FROM perception_traces").fetchone()
    actual_calls = conn.execute("SELECT count(*) FROM perception_traces t,json_each(t.builds_json) b,"
        "json_each(b.value,'$.calls') c").fetchone()[0]
    if actual != (sum(len(items) for items in builds.values()), context_count) or actual_calls != call_count:
        raise RuntimeError("Perception trace migration lost execution evidence")
    conn.execute("DROP TABLE perception_model_calls")
    conn.execute("DROP TABLE perception_builds")
    conn.execute("DROP TABLE model_request_contexts")
