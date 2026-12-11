"""字段与列同名：重载后的协议回注、反思定位、感知次数值，以及 024 回填。"""
from agent.types.tools import tool_output
import json
import shutil

from agent.core.perception.perception_engine import PerceptionBuilder
from agent.core.storage.sqlite import migrations
from agent.core.storage.sqlite.database import connect
from agent.core.storage.sqlite.execution_store import (
    ATTACHMENT_COLUMNS, MESSAGE_COLUMNS, TOOL_CALL_COLUMNS, TURN_COLUMNS,
)
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.core.storage.sqlite.session_store import _SESSION_COLUMNS
from agent.types.conversation import Message, MessageAttachment, Session, ToolCall
from agent.types.memory.scope import IdentityScope
from agent.types.memory.source import TurnRecord
from agent.types.model_usage import cache_hit_rate
from agent.types.perception.trace import ModelCallSummary, PerceptionBuildSummary, PerceptionTurnTrace


def _stored_fields(model, skip=()):
    return {
        name for name, field in model.model_fields.items()
        if name not in skip and not field.exclude
    }


def test_table_columns_match_stored_fields():
    assert _stored_fields(Message, {"attachments"}) == set(MESSAGE_COLUMNS)
    assert _stored_fields(MessageAttachment, {"message_id"}) == set(ATTACHMENT_COLUMNS)
    assert _stored_fields(ToolCall) == set(TOOL_CALL_COLUMNS)
    assert _stored_fields(TurnRecord) == set(TURN_COLUMNS) | {"sequence_no", "memory_pending"}
    assert _stored_fields(Session, {"messages", "tool_calls", "context_anchor", "context_verdicts"}) == set(_SESSION_COLUMNS)


def test_reload_keeps_protocol_assistant_and_iteration_tokens(tmp_path):
    storage = RuntimeStorage.open(tmp_path / "agent.db")
    scope = IdentityScope(tenant_id="cli", user_id="u")
    session = storage.sessions.get_or_create("slot", scope=scope, channel="cli", author_id="u")
    user = session.add_message(Message(role="user", content_text="看目录", turn_id="t"))
    assistant = session.add_message(Message(
        role="assistant", content_text="", turn_id="t", iteration=2, finish_reason="tool_calls",
    ))
    call = ToolCall(tool_call_id='fact', provider_tool_call_id='call_1', session_id=session.session_id, turn_id='t', tool_name='bash', arguments_json={'command': 'dir'}, status='success', created_at=1, finished_at=2, result_json=tool_output('ok'))
    session.tool_calls.append(call)
    session.add_message(Message(role="tool", content_text="ok", turn_id="t", tool_call_id="fact"))
    before = [PerceptionBuilder._map_message(message, session) for message in session.messages]
    trace = PerceptionTurnTrace(trace_id="t", builds=(
        PerceptionBuildSummary(
            iteration=1, calls=(ModelCallSummary(
                purpose="main", attempt=1, duration_ms=1,
                input_token_count=100, output_token_count=4, cached_input_tokens=60,
            ),),
        ),
        PerceptionBuildSummary(
            iteration=2, admission_projected_count=2, admission_missed_count=1,
            calls=(
                ModelCallSummary(
                    purpose="main", attempt=1, duration_ms=1,
                    input_token_count=40, output_token_count=2, cached_input_tokens=10,
                ),
                ModelCallSummary(
                    purpose="anchor", attempt=1, duration_ms=1,
                    input_token_count=5, output_token_count=1, cached_input_tokens=0,
                ),
            ),
        ),
    ))
    storage.sessions.commit_turn(session, TurnRecord(
        turn_id="t", session_id=session.session_id, user_message_id=user.message_id,
        started_at=1, finished_at=2, status="completed",
        input_token_count=trace.input_token_count, output_token_count=trace.output_token_count,
    ), scope=scope, perception=trace)
    loaded = RuntimeStorage.open(tmp_path / "agent.db").sessions.get_session(session.session_id)
    after = [PerceptionBuilder._map_message(message, loaded) for message in loaded.messages]
    assert after == before
    issuer = loaded.assistant_for("fact")
    assert issuer.message_id == assistant.message_id and issuer.iteration == 2
    saved = storage.executions.get_turn("t")["perception_trace"]
    rates = [
        cache_hit_rate(
            (item["input_token_count"], item["cached_input_tokens"])
            for item in build["calls"] if item["purpose"] == "main"
        )
        for build in saved["builds"]
    ]
    assert rates == [0.6, 0.25]
    assert saved["builds"][1]["admission_missed_count"] == 1
    main = next(item for item in saved["builds"][1]["calls"] if item["purpose"] == "main")
    assert main["input_token_count"] == 40


def test_024_backfill_drops_json_and_keeps_perception_numbers(tmp_path, monkeypatch):
    schema = tmp_path / "pre-024"
    schema.mkdir()
    current = migrations._SCHEMA_DIR
    for path in current.glob("*.sql"):
        if path.stem not in {"024_session_message_turn_columns", "025_model_request_contexts", "026_drop_arguments_text", "027_perception_traces", "028_unify_tool_output"}:
            shutil.copyfile(path, schema / path.name)
    database = tmp_path / "agent.db"
    scope = IdentityScope(organization_id="org", tenant_id="ten", user_id="user-1", project_id="proj")
    session_json = {
        "author_id": "user-1", "status": "active", "created_at": 1000, "updated_at": 1001,
        "latest_model_usage": {"usage": {"prompt_tokens": 120, "prompt_cache_hit_tokens": 40}},
    }
    turn_json = {
        "user_message_id": "m-user",
        "scope": scope.identity_payload(),
        "perception_trace": {"builds": [{
            "iteration": 1, "status": "built",
            "metrics": {"admission_projected_count": 2, "admission_missed_count": 1, "anchor_status": "not_needed"},
            "calls": [{"purpose": "main", "attempt": 1, "usage": {
                "prompt_tokens": 100, "completion_tokens": 4, "prompt_cache_hit_tokens": 60,
            }}],
        }]},
    }
    user_json = {"author_id": "user-1", "content": [
        {"type": "text", "text": "看目录"},
        {"type": "image", "path": "/a.png", "file_name": "a.png", "mime_type": "image/png", "size_bytes": 3},
    ]}
    assistant_json = {"metadata": {
        "iteration": 1, "finish_reason": "tool_calls",
        "tool_calls": [{"id": "call_1", "name": "bash", "arguments_raw": "{\"command\":\"dir\"}"}],
    }}
    tool_json = {"tool_call_ids": ["fact-1"], "metadata": {"tool_call_id": "call_1", "tool_name": "bash"}}
    conn = connect(database)
    monkeypatch.setattr(migrations, "_SCHEMA_DIR", schema)
    migrations.migrate(conn)
    monkeypatch.setattr(migrations, "_SCHEMA_DIR", current)
    conn.execute(
        "INSERT INTO sessions (session_id,session_key,is_current,scope_key,channel,last_active_at,session_json) "
        "VALUES ('s1','k',1,?,'cli',1000000,?)",
        (scope.storage_key, json.dumps(session_json)),
    )
    conn.execute(
        "INSERT INTO turns (turn_id,session_id,sequence_no,status,started_at,finished_at,"
        "input_token_count,output_token_count,error_text,turn_json,created_at) "
        "VALUES ('t','s1',1,'completed',1000000,1001000,100,4,NULL,?,1001000)",
        (json.dumps(turn_json),),
    )
    rows = (
        ("m-user", "t", 0, "user", "看目录", "user_authored", user_json),
        ("m-assistant", "t", 1, "assistant", "", "assistant_authored", assistant_json),
        ("m-tool", "t", 2, "tool", "ok", "tool_observed", tool_json),
    )
    conn.executemany(
        "INSERT INTO messages (message_id,session_id,turn_id,seq_id,role,content_text,source_type,created_at,message_json) "
        "VALUES (?, 's1', ?, ?, ?, ?, ?, 1000000, ?)",
        [(message_id, turn_id, seq, role, text, source, json.dumps(payload)) for message_id, turn_id, seq, role, text, source, payload in rows],
    )
    conn.commit()
    conn.close()
    storage = RuntimeStorage.open(database)
    with storage.db.read() as db:
        names = {
            table: {item[1] for item in db.execute(f"PRAGMA table_info({table})")}
            for table in ("sessions", "messages", "turns", "tool_calls")
        }
        assert "session_json" not in names["sessions"]
        assert "message_json" not in names["messages"]
        assert "turn_json" not in names["turns"]
        assert "reasoning_text" not in names["tool_calls"]
        session = db.execute(
            "SELECT organization_id,tenant_id,user_id,project_id,author_id,status,last_input_tokens "
            "FROM sessions WHERE session_id='s1'"
        ).fetchone()
        assert session == ("org", "ten", "user-1", "proj", "user-1", "active", 120)
        assert db.execute("SELECT user_message_id FROM turns WHERE turn_id='t'").fetchone()[0] == "m-user"
        call = db.execute(
            "SELECT provider_tool_call_id,tool_name,arguments_json,status FROM tool_calls WHERE tool_call_id='fact-1'"
        ).fetchone()
        assert call[0] == "call_1" and call[1] == "bash" and json.loads(call[2]) == {"command": "dir"} and call[3] == "success"
        attachment = db.execute(
            "SELECT type,path,file_name,mime_type,size_bytes FROM message_attachments WHERE message_id='m-user'"
        ).fetchone()
        assert attachment == ("image", "/a.png", "a.png", "image/png", 3)
        tokens = db.execute(
            "SELECT json_extract(builds_json,'$[0].calls[0].input_token_count'),"
            "json_extract(builds_json,'$[0].calls[0].output_token_count'),"
            "json_extract(builds_json,'$[0].calls[0].cached_input_tokens') FROM perception_traces WHERE turn_id='t'"
        ).fetchone()
        assert tokens == (100, 4, 60)
        metrics = db.execute(
            "SELECT admission_projected_count,admission_missed_count FROM perception_traces WHERE turn_id='t'"
        ).fetchone()
        assert metrics == (2, 1)
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
