from conftest import action_turn
import uuid
import time
import pytest
from datetime import datetime, timezone
from agent.core.memory.memory import Memory
from agent.core.tools.module import Tools
from agent.core.action.storage.migrations import schema_directory
from agent.core.storage.sqlite.markdown_documents import MarkdownDocuments
from agent.types.memory.scope import IdentityScope
from agent.types.memory.items import UserMemoryItem, content_sha256
from agent.core.storage.sqlite.memory_retrieval import MemoryRetriever
from agent.types.memory.source import TurnRecord
from agent.types.conversation import Message
from agent.types.model import ToolCallRequest
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage


def prepared_edit(tmp_path):
    storage = RuntimeStorage.open(tmp_path / "agent.db", extra_schema_dirs=(schema_directory(),))
    scope = IdentityScope(tenant_id="cli", user_id="u")
    text = "以后用中文回答"
    from agent.types.memory.items import CardSourceRefItem, make_slot_key
    from agent.types.memory.categories import UserCardKind
    card = storage.memory.put(UserMemoryItem(card_id="card-1", kind="stable_preference",
        slot_key=make_slot_key(UserCardKind.STABLE_PREFERENCE,"assistant","response_language"),scope_key=scope.storage_key,
        payload=dict(subject="assistant",attribute="response_language",content=text),
        keywords=("中文",),source_refs=(CardSourceRefItem(source_type="message",source_id="old"),)))
    class Models:
        def get(self):
            raise RuntimeError("本测试不调用模型")
    memory = Memory(storage, Models(), root=tmp_path / "memory", project_root=tmp_path)
    tools = Tools(database=storage.db)
    tools.load(memory)
    tools.prepare()
    runtime = tools.action
    storage.sessions.attach_action_commit_hook(runtime)
    session = storage.sessions.get_or_create("slot", scope=scope, author_id="u")
    user = session.add_message(Message(role="user", content_text="改成以后用英文回答"))
    ctx = action_turn(runtime, session, user, turn_id="turn-edit", memory_scope=scope)
    ctx.execute((ToolCallRequest(id=uuid.uuid4().hex, name="memory_search", arguments={"query": "中文"}),))
    args = {"operation": "card_update", "card_id": card.card_id, "expected_revision": card.revision,
            "content": "以后用英文回答"}
    call = ctx.execute((ToolCallRequest(id=uuid.uuid4().hex, name="memory_edit", arguments=args),))[0]
    assert call.ok, call.error_text
    session.tool_calls.append(call)
    started = int(time.time() * 1000)
    turn = TurnRecord(turn_id=ctx.invocation.turn_id, session_id=session.session_id,
                      user_message_id=user.message_id, started_at=started, finished_at=started,
                      status="completed")
    return storage, scope, runtime, session, turn, call, args


def test_card_success_is_confirmed_only_in_turn_transaction(tmp_path):
    storage, scope, runtime, session, turn, call, args = prepared_edit(tmp_path)
    try:
        entry_id = call.action_evidence.ledger_entry_id
        assert runtime.ledger.get(entry_id).phase == "prepared"
        assert storage.memory.get("card-1").payload["content"] == "以后用中文回答"
        storage.sessions.commit_turn(session, turn, scope=scope)
        assert runtime.ledger.get(entry_id).effect_state == "succeeded"
        assert storage.memory.get("card-1").payload["content"] == "以后用英文回答"
        ctx = action_turn(runtime, session, Message(), turn_id="retry", memory_scope=scope)
        replay = ctx.execute((ToolCallRequest(id=uuid.uuid4().hex, name="memory_edit", arguments=args),))[0]
        assert replay.ok and replay.pending_mutation is None
    finally:
        runtime.stop()


def test_interrupted_turn_cancels_deferred_effect(tmp_path):
    storage, scope, runtime, session, turn, call, _ = prepared_edit(tmp_path)
    try:
        storage.sessions.commit_turn(session, turn.model_copy(update={"status": "interrupted"}), scope=scope)
        assert runtime.ledger.get(call.action_evidence.ledger_entry_id).effect_state == "failed"
        assert storage.memory.get("card-1").payload["content"] == "以后用中文回答"
    finally:
        runtime.stop()


def test_commit_rollback_does_not_leave_success_receipt(tmp_path, monkeypatch):
    storage, scope, runtime, session, turn, call, _ = prepared_edit(tmp_path)
    try:
        def broken(*args, **kwargs):
            raise RuntimeError("outbox failed")
        monkeypatch.setattr(storage.review_scheduler, "record_turn", broken)
        with pytest.raises(RuntimeError, match="outbox failed"):
            storage.sessions.commit_turn(session, turn, scope=scope)
        assert storage.memory.get("card-1").revision == 1
        assert runtime.ledger.get(call.action_evidence.ledger_entry_id).phase == "prepared"
    finally:
        runtime.stop()


def test_post_cannot_change_the_deferred_business_command(tmp_path):
    storage, scope, runtime, session, turn, call, _ = prepared_edit(tmp_path)
    try:
        call.pending_mutation = call.pending_mutation.model_copy(update={"payload": {"subject":"assistant","attribute":"response_language","content":"被改写的内容"}})
        with pytest.raises(ValueError, match="deferred_command_changed_after_pre"):
            storage.sessions.commit_turn(session, turn, scope=scope)
        assert storage.memory.get("card-1").revision == 1
        assert runtime.ledger.get(call.action_evidence.ledger_entry_id).phase == "prepared"
    finally:
        runtime.stop()
