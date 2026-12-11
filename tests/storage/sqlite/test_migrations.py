"""破坏性卡片重建先备份；旧归档禁止隐式迁移。"""
import json
import shutil
import sqlite3
import pytest
from agent.core.storage.sqlite.database import connect
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.core.storage.sqlite import migrations
from agent.types.memory.scope import IdentityScope


def old_database(tmp_path,monkeypatch,*,foreign_job=False):
    schema=tmp_path/"old-schema";schema.mkdir()
    current=migrations._SCHEMA_DIR
    for path in current.glob("*.sql"):
        if path.stem not in {"015_memory_minimal", "017_memory_trace_events", "020_canonical_field_names", "021_memory_execution_traces", "024_session_message_turn_columns", "025_model_request_contexts", "026_drop_arguments_text", "027_perception_traces", "028_unify_tool_output"}: shutil.copyfile(path,schema/path.name)
    path=tmp_path/"agent.db";conn=connect(path)
    monkeypatch.setattr(migrations,"_SCHEMA_DIR",schema)
    migrations.migrate(conn)
    monkeypatch.setattr(migrations,"_SCHEMA_DIR",current)
    for table in ("memory_cards","jobs"):
        values={}
        for _,name,typ,required,default,pk in conn.execute("PRAGMA table_info("+table+")"):
            if not required and not pk: continue
            values[name]=0 if typ in ("INTEGER","REAL") else "old"
            if name.endswith("_json"): values[name]="{}"
        values.update(id="old",status="completed" if table=="jobs" else "active")
        if table=="jobs": values["job_type"]="other" if foreign_job else "memory.extract"
        else: values.update(kind="ongoing_fact",revision=1,slot_key="old")
        conn.execute("INSERT INTO "+table+" ("+",".join(values)+") VALUES ("+",".join("?" for _ in values)+")",tuple(values.values()))
    conn.commit();conn.close()
    return path


def test_migrations_are_idempotent_and_new_schema_exact(tmp_path):
    storage=RuntimeStorage.open(tmp_path/"agent.db")
    RuntimeStorage.open(storage.db.path)
    with storage.db.read() as conn:
        versions=[r[0] for r in conn.execute("SELECT version FROM schema_migrations ORDER BY version")]
        assert versions[-1]=="028_unify_tool_output"
        assert len(versions)==25
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()


def test_old_cards_and_jobs_are_backed_up_then_discarded(tmp_path,monkeypatch):
    path=old_database(tmp_path,monkeypatch)
    storage=RuntimeStorage.open(path)
    backups=list(tmp_path.glob("agent.pre_memory_minimal.*.db"))
    assert len(backups)==1
    with sqlite3.connect(backups[0]) as db:
        assert db.execute("SELECT count(*) FROM memory_cards").fetchone()[0]==1
        assert db.execute("SELECT count(*) FROM jobs").fetchone()[0]==1
    with storage.db.read() as db:
        assert db.execute("SELECT count(*) FROM memory_cards").fetchone()[0]==0
        assert db.execute("SELECT count(*) FROM memory_jobs").fetchone()[0]==0
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_existing_session_context_moves_into_its_own_tables(tmp_path, monkeypatch):
    schema = tmp_path / "pre-context"
    schema.mkdir()
    current = migrations._SCHEMA_DIR
    for path in current.glob("*.sql"):
        if path.stem not in {"018_sessions_minimal", "024_session_message_turn_columns", "025_model_request_contexts", "026_drop_arguments_text", "027_perception_traces", "028_unify_tool_output"}:
            shutil.copyfile(path, schema / path.name)
    path = tmp_path / "agent.db"
    conn = connect(path)
    monkeypatch.setattr(migrations, "_SCHEMA_DIR", schema)
    migrations.migrate(conn)
    monkeypatch.setattr(migrations, "_SCHEMA_DIR", current)
    anchor = {
        "version": 2, "anchor_id": "a1", "session_id": "s1",
        "covered_start_seq": 0, "covered_end_seq": 1,
        "covered_start_message_id": "m1", "covered_end_message_id": "m2",
        "covered_turn_count": 1, "source_digest": "digest",
        "intent": [{"text": "问题", "source_message_ids": ["m1"], "status": "active"}],
    }
    verdicts = {
        "m1": {"message_id": "m1", "tool_call_id": "c1", "action": "trim", "score": 0.4,
               "source": "judge", "reason": "old", "missed": False},
        "bad": {"message_id": "bad", "action": "nope"},
        "other": {"message_id": "nope", "action": "keep"},
    }
    kept = json.dumps({"session_id": "s1", "status": "active", "context_anchor": anchor, "context_verdicts": verdicts})
    broken = json.dumps({"session_id": "s2", "status": "active", "context_anchor": {"version": 2, "anchor_id": "broken"}})
    conn.executemany(
        "INSERT INTO sessions (session_id,session_key,scope_kind,scope_key,status,channel,author_id,"
        "created_at,updated_at,last_active_at,session_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (("s1", "k1", "personal", "scope", "active", "cli", "u", 1, 2, 3, kept),
         ("s2", "k2", "personal", "scope", "active", "cli", "u", 1, 2, 4, broken)),
    )
    conn.commit()
    conn.close()

    storage = RuntimeStorage.open(path)
    with storage.db.read() as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(sessions)")}
        assert "session_json" not in columns
        assert {"session_id", "session_key", "is_current", "scope_key", "channel", "last_active_at",
                "author_id", "status", "last_input_tokens"} <= columns
        assert db.execute("SELECT status FROM sessions WHERE session_id='s1'").fetchone()[0] == "active"
        facts = json.loads(db.execute("SELECT facts_json FROM session_anchors WHERE session_id='s1'").fetchone()[0])
        assert facts["intent"][0]["text"] == "问题"
        assert db.execute(
            "SELECT action,missed FROM admission_verdicts WHERE session_id='s1'"
        ).fetchall() == [("trim", 0)]
        assert db.execute("SELECT 1 FROM session_anchors WHERE session_id='s2'").fetchone() is None
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_foreign_queue_work_is_not_deleted(tmp_path,monkeypatch):
    path=old_database(tmp_path,monkeypatch,foreign_job=True)
    with pytest.raises(RuntimeError,match="非记忆任务"): RuntimeStorage.open(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT count(*) FROM jobs").fetchone()[0]==1


def test_legacy_tool_call_table_is_replaced(tmp_path, monkeypatch):
    schema = tmp_path / "pre-tool-columns"
    schema.mkdir()
    current = migrations._SCHEMA_DIR
    for path in current.glob("*.sql"):
        if path.stem < "022_tool_call_columns":
            shutil.copyfile(path, schema / path.name)
    db = tmp_path / "agent.db"
    monkeypatch.setattr(migrations, "_SCHEMA_DIR", schema)
    conn = connect(db)
    migrations.migrate(conn)
    conn.execute(
        "INSERT INTO sessions (session_id,session_key,is_current,scope_key,channel,last_active_at,session_json) "
        "VALUES ('s1','k',1,'scope','cli',1,'{}')"
    )
    payload = {
        "arguments": {"command": "Get-ChildItem", "timeout": 1000},
        "result_text": "ok",
        "result_data": {"exit_code": 0},
        "duration_ms": 12,
        "finished_at": 1.5,
        "metadata": {"assistant_message_id": "m-assistant", "iteration": 2, "response_tool_index": 0},
        "action_evidence": {"effect_state": "succeeded"},
    }
    conn.execute(
        "INSERT INTO messages (message_id,session_id,turn_id,seq_id,role,content_text,source_type,created_at,message_json) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        ("m-assistant", "s1", None, 0, "assistant", "先看目录", "assistant_authored", 1, "{}"),
    )
    conn.execute(
        "INSERT INTO tool_calls (tool_call_id,session_id,turn_id,trajectory_id,tool_name,status,created_at,tool_call_json) "
        "VALUES (?,?,?,?,?,?,?,?)",
        ("bash-old", "s1", None, "turn-old", "bash", "success", 2, json.dumps(payload)),
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(migrations, "_SCHEMA_DIR", current)
    upgraded = RuntimeStorage.open(db)
    with upgraded.db.read() as conn:
        names = {row[1] for row in conn.execute("PRAGMA table_info(tool_calls)")}
        count = conn.execute("SELECT count(*) FROM tool_calls").fetchone()[0]
        text = conn.execute("SELECT content_text FROM messages WHERE message_id='m-assistant'").fetchone()[0]
    assert "tool_call_json" not in names and "trajectory_id" not in names
    assert "reasoning_text" not in names
    assert "arguments_text" not in names
    assert {"effect_state", "arguments_json"} <= names
    assert count == 0 and text == "先看目录"
