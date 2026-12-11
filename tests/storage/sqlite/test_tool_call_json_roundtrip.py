"""迁移后的 JSON 表示不能阻断历史会话续写，事实变化仍须拒绝。"""
from agent.types.tools import tool_output
import pytest

from agent.core.storage.sqlite.errors import AuditConflictError
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.types.conversation import Message, ToolCall
from agent.types.memory.scope import IdentityScope
from agent.types.memory.source import TurnRecord


def _historical_session(tmp_path):
    storage = RuntimeStorage.open(tmp_path / "agent.db")
    scope = IdentityScope(tenant_id="wechat", user_id="user")
    session = storage.sessions.get_or_create("wechat-session", scope=scope, channel="wechat", author_id="user")
    user = session.add_message(Message(role="user", content_text="看目录", turn_id="first"))
    session.add_message(Message(role="assistant", content_text="", turn_id="first"))
    session.tool_calls.append(ToolCall(tool_call_id='historical-call', session_id=session.session_id, turn_id='first', tool_name='bash', arguments_json={'timeout': 1000, 'command': 'dir', 'path': '目录'}, status='success', created_at=1, finished_at=2, result_json=tool_output('ok', **{'z': 1, 'a': {'b': 2, 'a': 3}} or {})))
    session.add_message(Message(role="tool", content_text="ok", tool_call_id="historical-call", turn_id="first"))
    storage.sessions.commit_turn(session, TurnRecord(
        turn_id="first", session_id=session.session_id, user_message_id=user.message_id,
        status="completed", started_at=1, finished_at=2,
    ), scope=scope)
    with storage.db.write() as conn:
        conn.execute(
            "UPDATE tool_calls SET arguments_json=?,result_json=? WHERE tool_call_id='historical-call'",
            ('{"timeout": 1000, "command": "dir", "path": "\\u76ee\\u5f55"}',
             '{"z":1,"a":{"b":2,"a":3}}'),
        )
    loaded = RuntimeStorage.open(storage.db.path).sessions.get_session(session.session_id)
    return storage, scope, loaded


def _next_turn(session):
    user = session.add_message(Message(role="user", content_text="hi", turn_id="second"))
    session.add_message(Message(role="assistant", content_text="OK", turn_id="second"))
    return TurnRecord(
        turn_id="second", session_id=session.session_id, user_message_id=user.message_id,
        status="completed", started_at=3, finished_at=4,
    )


def test_reloaded_migrated_tool_json_can_be_committed_in_next_turn(tmp_path):
    storage, scope, session = _historical_session(tmp_path)
    with storage.db.read() as conn:
        before = conn.execute("SELECT * FROM tool_calls WHERE tool_call_id='historical-call'").fetchone()

    storage.sessions.commit_turn(session, _next_turn(session), scope=scope)

    loaded = storage.sessions.get_session(session.session_id)
    assert [message.content_text for message in loaded.messages][-2:] == ["hi", "OK"]
    assert storage.executions.get_record("second").status == "completed"
    with storage.db.read() as conn:
        assert conn.execute("SELECT * FROM tool_calls WHERE tool_call_id='historical-call'").fetchone() == before


@pytest.mark.parametrize("field,value", [
    ("arguments_json", {"command": "del"}),
    ("result_json", {"z": 2, "a": {"b": 2, "a": 3}}),
])
def test_reloaded_tool_content_change_still_conflicts(tmp_path, field, value):
    storage, scope, session = _historical_session(tmp_path)
    setattr(session.tool_calls[0], field, value)

    with pytest.raises(AuditConflictError):
        storage.sessions.commit_turn(session, _next_turn(session), scope=scope)

    assert storage.executions.get_record("second") is None
    assert len(storage.sessions.get_session(session.session_id).messages) == 3
