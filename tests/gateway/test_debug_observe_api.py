"""只读表目录与 trace 模块接口。"""
from __future__ import annotations

import pytest

from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.core.memory.memory_context_loader import MemoryContextLoader
from agent.core.memory.memory_scope import build_memory_scope
from agent.types.memory.trace import MemoryRun, MemoryStep
from agent.types.memory.source import TurnRecord
from agent.types.conversation import Message
from agent.types.perception.trace import ModelCallSummary, PerceptionBuildSummary, PerceptionTurnTrace
from agent.types.channel import SessionSource
from agent.core.storage.sqlite.document_registry import SqliteDocumentRegistry
from agent.core.storage.sqlite.session_store import SqliteSessionStore
from tests.gateway.test_debug_memory_api import _gateway, _get, _start_server, _stop_server, _turn


@pytest.fixture
def memory_stack(tmp_path):
    db = tmp_path / "memory.db"
    root = tmp_path / "memory"
    store = RuntimeStorage.open(db).sessions
    memory_context = MemoryContextLoader(
        root=root,
        document_registry=RuntimeStorage.open(db).documents,
    )
    source = SessionSource(
        channel="frontier", chat_id="web", chat_type="dm", user_id="web-user"
    )
    scope = build_memory_scope(source)
    session = store.get_or_create(
        "agent:main:frontier:dm:web",
        scope=scope,
        channel="frontier",
        author_id="web-user",
    )
    session.add_message(Message(role="user", content_text="debug-me"))
    store.commit_turn(session, _turn(session, scope), scope=scope)
    return {
        "store": store,
        "memory_context": memory_context,
        "session": session,
        "scope": scope,
        "db": db,
    }


def _serve(memory_stack, databases, *, enable_memory_debug):
    return _start_server(
        _gateway(memory_stack),
        enable_memory_debug=enable_memory_debug,
        observe_databases=databases,
    )


def test_observe_routes_404_when_flag_off(memory_stack):
    server, port = _serve(memory_stack, {"agent": memory_stack["db"]}, enable_memory_debug=False)
    try:
        status, body = _get(port, "/api/debug/tables")
        assert status == 404
        assert "error" in body
        status, body = _get(port, "/api/debug/traces/event?event_id=unknown")
        assert status == 404
        status, body = _get(port, "/api/debug/traces/modules")
        assert status == 404
    finally:
        _stop_server(server)


def test_table_catalog_lists_sessions_and_side_database(memory_stack, tmp_path):
    audit_path = tmp_path / "evolution_audit.db"
    RuntimeStorage.open(audit_path).audit
    server, port = _serve(
        memory_stack,
        {
            "agent": memory_stack["db"],
            "evolution_audit": audit_path,
        },
        enable_memory_debug=True,
    )
    try:
        status, body = _get(port, "/api/debug/tables")
        assert status == 200
        by_name = {item["name"]: item for item in body["databases"]}
        session_tables = {table["name"] for table in by_name["agent"]["tables"]}
        assert [item["id"] for item in body["modules"]] == [
            "conversation", "trace", "memory", "action", "skills", "evaluation", "system", "other"]
        tables = {table["name"]: table for table in by_name["agent"]["tables"]}
        assert tables["sessions"]["module_id"] == "conversation"
        assert tables["memory_cards"]["module_id"] == "memory"
        assert tables["audit_events"]["module_id"] == "system"
        assert tables["skill_versions"]["module_id"] == "skills"
        assert all(table["module_id"] == "action" for name, table in tables.items() if name.startswith("action_"))
        assert all(table["module_id"] == "evaluation" for name, table in tables.items() if name.startswith("eval_"))
        assert "turn_json" not in {c["name"] for c in tables["turns"]["columns"]}
        assert next(c for c in tables["tool_calls"]["columns"] if c["name"] == "arguments_json")["group"] == "Raw payload"
        assert next(c for c in tables["turns"]["columns"] if c["name"] == "input_token_count")["group"] == "API usage"
        assert "sessions" in session_tables
        assert "turns" in session_tables
        session_columns = next(
            table["columns"]
            for table in by_name["agent"]["tables"]
            if table["name"] == "sessions"
        )
        assert any(column["name"] == "session_id" and column["pk"] for column in session_columns)
        assert "audit_events" in {table["name"] for table in by_name["agent"]["tables"]}
        assert {"memory_cards", "memory_jobs"} <= session_tables
        assert not {"memory_experiences","memory_evidence","memory_terms","memory_card_versions","memory_conflicts"}.intersection(session_tables)

        status, page = _get(
            port, "/api/debug/tables/rows?database=agent&table=sessions&limit=1&offset=0"
        )
        assert status == 200
        assert page["total"] >= 1
        assert len(page["rows"]) == 1
        assert page["rows"][0]["session_id"] == memory_stack["session"].session_id

        status, filtered = _get(
            port, '/api/debug/tables/rows?database=agent&table=sessions&filters=%7B%22channel%22%3A%22frontier%22%7D'
        )
        assert status == 200
        assert filtered["total"] >= 1
        assert filtered["filter_options"]["channel"] == ["frontier"]
        assert all(row["channel"] == "frontier" for row in filtered["rows"])

        status, rejected = _get(
            port, "/api/debug/tables/rows?database=agent&table=not_a_table"
        )
        assert status == 400
        assert rejected["error"] == "unknown table"
    finally:
        _stop_server(server)


def test_trace_modules_read_perception_note_and_memory_rows(memory_stack):
    session = memory_stack["session"]
    scope = memory_stack["scope"]
    session.add_message(Message(role="user", content_text="perception-row"))
    memory_stack["store"].commit_turn(
        session,
        TurnRecord(
            turn_id="t-prec",
            session_id=session.session_id,
            user_message_id=session.messages[-1].message_id,
            started_at=1002,
            finished_at=1003,
            status="completed",
        ),
        scope=scope,
        perception=PerceptionTurnTrace(trace_id="t-prec", builds=(PerceptionBuildSummary(
            iteration=1, anchor_status="not_needed", admission_projected_count=2, admission_missed_count=1,
            calls=(ModelCallSummary(purpose="main", attempt=1, duration_ms=2, input_token_count=100,
                                    output_token_count=4, cached_input_tokens=60),),
        ),)),
    )
    RuntimeStorage.open(memory_stack["db"]).memory_traces.put(
        MemoryRun(run_id="run-1",scope_key=scope.storage_key,name="memory.turn",status="succeeded",
            steps=(MemoryStep(name="markdown.read",status="loaded",outputs={"source_ref":"file:policy.md","content":"original"}),)),
        turn_ids=("t-prec",))
    server, port = _serve(memory_stack, {"agent": memory_stack["db"]}, enable_memory_debug=True)
    try:
        status, modules = _get(port, "/api/debug/traces/modules")
        assert status == 200
        by_module = {item["module"]: item for item in modules["modules"]}
        assert set(by_module) == {"perception", "memory"}
        assert by_module["perception"]["persisted"] is True
        assert "质量摘要" in by_module["perception"]["note"]
        assert by_module["memory"]["note"] is None

        status, perception = _get(port, "/api/debug/traces?module=perception")
        assert status == 200
        names = [column["name"] for column in perception["columns"]]
        assert "trace_id" in names
        assert not {"conversation", "records", "dropped_count", "message_count"}.intersection(names)
        assert "readback_miss_rate" in names
        row = perception["rows"][0]
        assert row["trace_id"] == "t-prec"
        assert row["readback_miss_rate"] == 0.5
        assert row["input_token_count"] == 100
        assert row["cache_hit_rate"] == 0.6
        assert next(column for column in perception["columns"] if column["name"] == "cache_hit_rate")["group"] == "API usage"
        assert row["status"] == "degraded"
        status, detail = _get(port, '/api/debug/memory/trace?turn_id=t-prec&iteration=1')
        assert status == 200
        assert detail["build"]["cache_hit_rate"] == 0.6
        assert detail["build"]["calls"][0]["cache_hit_rate"] == 0.6
        assert detail["build"]["calls"][0]["cached_input_tokens"] == 60
        assert "usage" not in detail["build"]["calls"][0]
        status, filtered = _get(port, '/api/debug/traces?module=perception&filters=%7B%22anchor_status%22%3A%22not_needed%22%7D')
        assert status == 200 and filtered["total"] == 1

        status, memory = _get(port, "/api/debug/traces?module=memory")
        assert status == 200
        trace_id=memory['rows'][0]['trace_id']
        assert memory["rows"][0]["turn_id"] == "t-prec"
        assert "event_type" not in memory["rows"][0]
        assert "items" not in memory["rows"][0]
        assert [column['name'] for column in memory['columns']][:6]==names[:6]
        assert memory['rows'][0]['created_at']==perception['rows'][0]['created_at']
        assert 'started_at' not in memory['rows'][0]

        assert "event_type" not in memory["filter_options"]
        status, filtered = _get(
            port, '/api/debug/traces?module=memory&filters=%7B%22status%22%3A%22ok%22%7D'
        )
        assert status == 200 and filtered["total"] == 1
        assert filtered["rows"][0]["status"] == "ok"
        status, filtered = _get(port, '/api/debug/traces?module=memory&filters=%7B%22turn_id%22%3A%22t-prec%22%7D')
        assert status == 200 and filtered["total"] == 1
        status, detail = _get(port, '/api/debug/traces/memory?trace_id='+trace_id)
        assert status == 200 and detail["trace"]["trace_id"] == trace_id
        status, run = _get(port, '/api/debug/traces/memory/run?trace_id='+trace_id+'&run_id=run-1')
        assert status == 200 and run['steps'][0]['outputs']['content']=='original'
        status, source = _get(port, '/api/debug/traces/memory/source?trace_id='+trace_id+'&source_ref=file%3Apolicy.md')
        assert status == 200 and not source["available"]
        status, rejected = _get(port, '/api/debug/traces/memory/source?trace_id='+trace_id+'&source_ref=card%3Aunrelated')
        assert status == 400

        status, rejected = _get(port, "/api/debug/traces?module=skill")
        assert status == 400
        assert rejected["error"] == "unknown module"
    finally:
        _stop_server(server)
