"""One frontend row keeps every iteration, retry and full request across migration/restart."""
import json
import shutil
import sqlite3

import pytest

from agent.core.gateway.trace_modules import list_traces
from agent.core.storage.sqlite import migrations
from agent.core.storage.sqlite.errors import AuditConflictError
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.types.conversation import Message
from agent.types.memory.scope import IdentityScope
from agent.types.memory.source import TurnRecord
from agent.types.perception.trace import ModelCallSummary, PerceptionBuildSummary, PerceptionTurnTrace


def context(turn_id="t", *, iteration=1, attempt=1, failed=False):
    return dict(turn_id=turn_id, iteration=iteration, purpose="main", attempt=attempt,
        provider="fake", model="model", started_at=10, finished_at=20,
        status="failed" if failed else "succeeded", error_text="timeout" if failed else None,
        format="model_input", payload=dict(messages=[dict(role="user", content="完整输入🙂\n" * 1000)], tools=[]))


def session_for(storage):
    scope = IdentityScope(tenant_id="cli", user_id="u")
    session = storage.sessions.get_or_create("slot", scope=scope, channel="cli", author_id="u")
    user = session.add_message(Message(role="user", content_text="question", turn_id="t"))
    turn = TurnRecord(turn_id="t", session_id=session.session_id, user_message_id=user.message_id,
        started_at=1, finished_at=30, status="completed")
    return scope, session, turn


def example_trace():
    return PerceptionTurnTrace(trace_id="t", builds=(
        PerceptionBuildSummary(iteration=1, build_duration_ms=4, calls=(
            ModelCallSummary(attempt=1, duration_ms=1, error_text="timeout", input_token_count=100,
                output_token_count=10, cached_input_tokens=25),
            ModelCallSummary(attempt=2, duration_ms=2, input_token_count=60,
                output_token_count=4, cached_input_tokens=20),
        )),
        PerceptionBuildSummary(iteration=2, build_duration_ms=6, admission_projected_count=2,
            admission_missed_count=1, calls=(
                ModelCallSummary(attempt=1, duration_ms=3, input_token_count=80,
                    output_token_count=8, cached_input_tokens=40),
                ModelCallSummary(purpose="anchor", attempt=1, duration_ms=1,
                    input_token_count=5, output_token_count=2, cached_input_tokens=0),
            )),
    ))


@pytest.mark.parametrize("capture_first", [True, False])
def test_one_row_survives_capture_commit_restart_and_late_capture(tmp_path, capture_first):
    storage = RuntimeStorage.open(tmp_path / "agent.db")
    scope, session, turn = session_for(storage)
    trace = example_trace()
    request = context(failed=True)
    if capture_first:
        storage.request_contexts.put(request)
    storage.sessions.commit_turn(session, turn, scope=scope, perception=trace)
    if not capture_first:
        storage.request_contexts.put(request)
    storage.request_contexts.put(context(attempt=2))
    storage.request_contexts.put(context(iteration=2))
    restored = RuntimeStorage.open(storage.db.path)
    assert restored.executions.get_turn("t")["perception_trace"] == trace.model_dump(mode="json")
    assert restored.request_contexts.get("t", 1, "main", 1) == request
    restored.request_contexts.put(request)
    with pytest.raises(AuditConflictError):
        restored.request_contexts.put({**request, "payload": {}})
    with pytest.raises(AuditConflictError):
        restored.sessions.commit_turn(session, turn, scope=scope,
            perception=trace.model_copy(update={"builds": trace.builds[:1]}))
    with restored.db.read() as conn:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "perception_traces" in names
        assert not names.intersection({"perception_builds", "perception_model_calls", "model_request_contexts"})
        assert conn.execute("SELECT count(*) FROM perception_traces").fetchone() == (1,)
        saved = conn.execute("SELECT build_count,build_duration_ms,status,input_token_count,output_token_count,"
            "cache_hit_rate,readback_miss_rate,anchor_input_tokens,anchor_output_tokens,"
            "json_array_length(request_contexts_json) FROM perception_traces").fetchone()
        assert saved == (2, 10, "degraded", 240, 22, 85 / 240, 0.5, 5, 2, 3)
    page = list_traces({"agent": storage.db.path}, "perception", session_id=session.session_id,
        limit=1, offset=0, filters={"anchor_status": "not_needed"})
    assert page["total"] == 1
    row = page["rows"][0]
    assert row["trace_id"] == row["turn_id"] == "t"
    assert row["created_at"] == "30" and row["build_count"] == 2
    assert row["cache_hit_rate"] == 85 / 240 and row["status"] == "degraded"
    assert "完整输入🙂" not in json.dumps(page, ensure_ascii=False)
    assert not {"builds_json", "request_contexts_json"}.intersection(row)


def test_request_evidence_survives_rolled_back_turn_commit(tmp_path):
    storage = RuntimeStorage.open(tmp_path / "agent.db")
    scope, session, turn = session_for(storage)
    request = context()
    storage.request_contexts.put(request)
    # Failing validation after inserting the turn must roll back the turn, not its prior request.
    with pytest.raises(AuditConflictError):
        storage.sessions.commit_turn(session, turn, scope=scope,
            perception=example_trace().model_copy(update={"trace_id": "other"}))
    assert storage.executions.get_turn("t") is None
    assert RuntimeStorage.open(storage.db.path).request_contexts.get("t", 1, "main", 1) == request
    with storage.db.read() as conn:
        assert conn.execute("SELECT count(*),build_count,session_id FROM perception_traces").fetchone() == (1, 0, None)
    assert list_traces({"agent": storage.db.path}, "perception", session_id=None, limit=10, offset=0)["total"] == 0


def test_027_merges_old_tables_without_losing_attempts_or_uncommitted_requests(tmp_path, monkeypatch):
    schema = tmp_path / "pre-027"
    schema.mkdir()
    current = migrations._SCHEMA_DIR
    for path in current.glob("*.sql"):
        if path.stem < "027":
            shutil.copyfile(path, schema / path.name)
    with monkeypatch.context() as patch:
        patch.setattr(migrations, "_SCHEMA_DIR", schema)
        old = RuntimeStorage.open(tmp_path / "agent.db")
    scope, session, turn = session_for(old)
    trace = example_trace()
    requests = [context(failed=True), context(attempt=2), context(iteration=2), context("orphan", failed=True)]
    with old.db.write() as conn:
        conn.execute("INSERT INTO turns (turn_id,session_id,sequence_no,status,started_at,finished_at,user_message_id) "
            "VALUES ('t',?,0,'completed',1,30,?)", (session.session_id, turn.user_message_id))
        for build in trace.builds:
            values = build.model_dump(exclude={"calls", "records"})
            conn.execute("INSERT INTO perception_builds (turn_id," + ",".join(values) + ") VALUES ("
                + ",".join("?" for _ in range(len(values) + 1)) + ")", ("t", *values.values()))
            for call in build.calls:
                values = call.model_dump()
                conn.execute("INSERT INTO perception_model_calls (turn_id,iteration," + ",".join(values) + ") VALUES ("
                    + ",".join("?" for _ in range(len(values) + 2)) + ")", ("t", build.iteration, *values.values()))
        for request in requests:
            values = {k: v for k, v in request.items() if k != "payload"}
            values["payload_json"] = json.dumps(request["payload"], ensure_ascii=False)
            conn.execute("INSERT INTO model_request_contexts (" + ",".join(values) + ") VALUES ("
                + ",".join("?" for _ in values) + ")", tuple(values.values()))
    restored = RuntimeStorage.open(old.db.path)
    RuntimeStorage.open(old.db.path)
    expected = trace.model_dump(mode="json")
    for build in expected["builds"]:
        build["calls"].sort(key=lambda call: (call["purpose"], call["attempt"]))
    assert restored.executions.get_turn("t")["perception_trace"] == expected
    for request in requests:
        assert restored.request_contexts.get(request["turn_id"], request["iteration"], "main", request["attempt"]) == request
    with restored.db.read() as conn:
        assert conn.execute("SELECT count(*) FROM perception_traces").fetchone() == (2,)
        assert conn.execute("SELECT input_token_count,output_token_count,build_count FROM perception_traces WHERE turn_id='t'").fetchone() == (240, 22, 2)
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    backups = list((tmp_path / "backups").glob("agent.before-perception-traces.*.db"))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as backup:
        assert backup.execute("SELECT count(*) FROM perception_builds").fetchone() == (2,)
        assert backup.execute("SELECT count(*) FROM perception_model_calls").fetchone() == (4,)
        assert backup.execute("SELECT count(*) FROM model_request_contexts").fetchone() == (4,)
