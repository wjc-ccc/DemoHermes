import json
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.types.conversation import Message, Session, ToolCall


def test_new_database_uses_content_names_and_removes_unused_document_fields(tmp_path):
    storage = RuntimeStorage.open(tmp_path / "agent.db")
    with storage.db.read() as conn:
        for table, field in {"sessions": "session_json", "turns": "turn_json", "messages": "message_json"}.items():
            columns = {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
            assert field not in columns
            assert "payload_json" not in columns
        for table, field in {"eval_datasets": "dataset_json", "eval_cases": "case_json",
                             "eval_questions": "question_json"}.items():
            columns = {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
            assert field in columns
            assert "payload_json" not in columns
        documents = {row[1] for row in conn.execute('PRAGMA table_info(memory_documents)')}
        assert documents == {"document_id", "scope_key", "user_id", "type", "path", "content_hash", "last_loaded_at"}
        versions = {row[1] for row in conn.execute('PRAGMA table_info(memory_document_versions)')}
        assert versions == {"document_id", "revision", "content", "content_hash", "actor", "reason", "source_ref", "created_at"}
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='context_documents'").fetchone() is None
        turns = {row[1] for row in conn.execute('PRAGMA table_info(turns)')}
        assert {"finished_at", "error_text"} <= turns
        tools = {row[1] for row in conn.execute('PRAGMA table_info(tool_calls)')}
        assert "reasoning_text" not in tools
        assert "arguments_text" not in tools and "result_text" not in tools
        assert {"error_text", "effect_state",
                "finished_at", "duration_ms", "arguments_json", "result_json",
                "provider_tool_call_id", "readback_reference"} <= tools
        assert "tool_call_json" not in tools and "trajectory_id" not in tools
        assert "assistant_message_id" not in tools and "iteration" not in tools
        questions = {row[1] for row in conn.execute('PRAGMA table_info(eval_questions)')}
        assert {"question_schema_version", "history_end_turn_id"} <= questions
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_conversation_count_is_derived_and_tool_fields_have_one_canonical_name():
    session = Session(message_count=999)
    session.add_message(Message(role="user", content_text="first"))
    session.add_message(Message(role="assistant", content_text="second"))
    session.messages.pop()
    assert session.message_count == 1
    assert "message_count" not in session.model_dump()
    legacy = ToolCall(duration_ms=123, result_json={"value": 2})
    wire = legacy.model_dump(mode="json")
    assert wire["duration_ms"] == 123 and wire["result_json"] == {"value": 2}
    assert "error_text" in wire and "arguments_json" in wire


