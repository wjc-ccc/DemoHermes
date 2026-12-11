from __future__ import annotations
from agent.types.tools import ToolInvocationContext

import time
from datetime import datetime, timezone

from agent.core.storage.sqlite.markdown_documents import MarkdownDocuments


def test_manual_tool_rejects_model_supplied_path_and_target_user(tmp_path):
    storage = RuntimeStorage.open(tmp_path / "manual-auth.db")
    documents = MarkdownDocuments(tmp_path / "manuals", storage.db)
    scope = IdentityScope(user_id="current-user")
    current = documents.read(scope)
    tool = MemoryEditor(storage.memory, documents)
    for extra in ({"path": "POLICY.md"}, {"user_id": "another-user"}):
        result = tool.execute({"operation": "manual_replace", "content": "forbidden", "expected_hash": current.disk_hash, "reason": "test", **extra}, context=ToolInvocationContext(memory_scope=scope, source_message_id="m1"))
        assert not result.ok
    assert documents.read(scope).snapshot.content == ""
from agent.types.memory.scope import IdentityScope
from agent.types.memory.items import UserMemoryItem, content_sha256
from agent.types.memory.source import TurnRecord
from agent.types.conversation import Message, ToolCall
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.core.memory.edit import MemoryEditor


def _seed_card(storage, scope):
    content = "以后用中文回答"
    return storage.memory.put(UserMemoryItem(card_id="card-1",kind="stable_preference",
        slot_key="stable_preference:assistant:response_language",scope_key=scope.storage_key,
        payload=dict(subject="assistant",attribute="response_language",content=content),keywords=("中文",)))


def _run_edit(storage, tool, scope, index, user_text, edit_args, *, completed=True):
    session = storage.sessions.get_or_create("slot", scope=scope)
    user = session.add_message(Message(
        message_id=f"user-{index}", role="user", content_text=user_text,
        created_at=index,
    ))
    result = tool.execute({**edit_args}, context=ToolInvocationContext(memory_scope=scope, source_message_id=user.message_id))
    assert result.ok, result.error
    call = ToolCall(tool_call_id=f"tool-{index}", session_id=session.session_id, turn_id=f"turn-{index}", tool_name="memory_edit", status="success", pending_mutation=result.pending_mutation, result_json={**(result.output or {}), "text": result.text})
    session.tool_calls.append(call)
    session.add_message(Message(
        message_id=f"assistant-{index}", role="assistant", content_text="收到"
    ))
    turn = TurnRecord(
        turn_id=f"turn-{index}", session_id=session.session_id,
        user_message_id=user.message_id, started_at=index, finished_at=index + 1,
        status="completed" if completed else "interrupted",
    )
    storage.sessions.commit_turn(session, turn, scope=scope)


def test_update_and_delete_existing_card_commit_only_after_completed_turn(tmp_path):
    storage = RuntimeStorage.open(tmp_path / "agent.db")
    scope = IdentityScope(tenant_id="cli", user_id="u1")
    card = _seed_card(storage, scope)
    editor = MarkdownDocuments(tmp_path / "memory", storage.db)
    tool = MemoryEditor(storage.memory, editor)
    _run_edit(storage, tool, scope, 1, "改成以后用英文回答", {
        "operation": "card_update", "card_id": card.card_id,
        "expected_revision": card.revision,
        "content": "以后用英文回答",
    }, completed=False)
    assert storage.memory.get(card.card_id).payload["content"] == "以后用中文回答"
    _run_edit(storage, tool, scope, 2, "改成以后用英文回答", {
        "operation": "card_update", "card_id": card.card_id,
        "expected_revision": card.revision,
        "content": "以后用英文回答",
    })
    changed = storage.memory.get(card.card_id)
    assert changed.payload["content"] == "以后用英文回答"
    assert changed.revision == 2
    assert editor.read(scope).snapshot.content == ""
    _run_edit(storage, tool, scope, 3, "忘掉回复语言偏好", {
        "operation": "card_delete", "card_id": card.card_id,
        "expected_revision": changed.revision,
    })
    assert storage.memory.search(scope, "", statuses=("active",)) == ()
    assert storage.memory.get(card.card_id).status.value == "deleted"


def test_correction_phrase_can_overwrite_explicit_profile(tmp_path):
    storage = RuntimeStorage.open(tmp_path / "agent.db")
    scope = IdentityScope(tenant_id="cli", user_id="u1")
    content = "用户是 Python 后端工程师。"
    card = storage.memory.put(UserMemoryItem(card_id="card-1",kind="profile",scope_key=scope.storage_key,
        slot_key="profile:user:profession",payload=dict(subject="user",attribute="profession",content=content),keywords=("职业",)))
    tool = MemoryEditor(storage.memory, MarkdownDocuments(tmp_path / "memory", storage.db))
    _run_edit(storage, tool, scope, 1, "更正一下我的职业：我已经转岗，现在是 Go 后端工程师。", {
        "operation": "card_update", "card_id": f"card:{card.card_id}",
        "expected_revision": card.revision,
        "content": "用户现在是 Go 后端工程师。",
    })
    assert storage.memory.get(card.card_id).payload["content"] == "用户现在是 Go 后端工程师。"


def test_fact_card_update_rejects_experience_fields_before_commit(tmp_path):
    storage = RuntimeStorage.open(tmp_path / "agent.db")
    scope = IdentityScope(tenant_id="cli", user_id="u1")
    card = _seed_card(storage, scope)
    tool = MemoryEditor(storage.memory, MarkdownDocuments(tmp_path / "memory", storage.db))
    result = tool.execute({"operation": "card_update", "card_id": card.card_id, "expected_revision": card.revision, "content": "以后用英文回答", "applicability": "长期有效", "outcome_status": "observed"}, context=ToolInvocationContext(memory_scope=scope, source_message_id="m"))
    assert not result.ok and "事实不填写经验字段" in result.error


def test_tool_cannot_create_card_or_change_other_users_card(tmp_path):
    storage = RuntimeStorage.open(tmp_path / "agent.db")
    owner = IdentityScope(tenant_id="cli", user_id="owner")
    other = IdentityScope(tenant_id="cli", user_id="other")
    card = _seed_card(storage, owner)
    tool = MemoryEditor(storage.memory, MarkdownDocuments(tmp_path / "memory", storage.db))
    assert not tool.execute({"operation": "card_set"}, context=ToolInvocationContext(memory_scope=owner, source_message_id="m")).ok
    assert not tool.execute({"operation": "card_update", "card_id": card.card_id, "expected_revision": card.revision, "kind": "ongoing_fact", "content": "以后用英文回答"}, context=ToolInvocationContext(memory_scope=owner, source_message_id="m")).ok
    assert not tool.execute({"operation": "card_update", "card_id": card.card_id, "expected_revision": card.revision, "content": "以后用英文回答"}, context=ToolInvocationContext(memory_scope=other, source_message_id="m")).ok
    assert not tool.execute({"operation": "card_delete", "card_id": card.card_id}, context=ToolInvocationContext(memory_scope=owner, source_message_id="m")).ok

