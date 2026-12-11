"""历史账本身份一次迁移；不会重新授予权限或改变原授权消息。"""
import json
import shutil
from pathlib import Path
import pytest
from agent.core.action.context import ActionContext
from agent.core.action.storage.invocation_migration import migrate_invocation_contexts
from agent.core.action.storage.migrations import schema_directory
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.types.action.execution import ActionItem
from agent.types.memory.scope import IdentityScope


def _legacy_context(session, scope):
    return {"agent_id": "main", "actor_id": "requester", "role": "owner",
        "scope_key": scope.storage_key, "session_id": session.session_id,
        "session_key": session.session_key, "turn_id": "original-turn",
        "source_message_id": "original-authorization", "toolset": {"name": "default", "tools": []},
        "memory_identity": {}, "plan_id": "original-plan", "step_id": "step"}


def _legacy_database(tmp_path):
    old_schema = tmp_path / "old-schema"
    old_schema.mkdir()
    for source in schema_directory().glob("*.sql"):
        if source.stem != "010_action_invocation":
            shutil.copyfile(source, old_schema / source.name)
    storage = RuntimeStorage.open(tmp_path / "legacy.db", extra_schema_dirs=(old_schema,))
    scope = IdentityScope(tenant_id="cli", user_id="u")
    session = storage.sessions.get_or_create("slot", scope=scope, channel="cli", author_id="requester")
    context = _legacy_context(session, scope)
    item = ActionItem(entry_id="original", idempotency_key="business-key", tool_name="pay",
        scope_key=scope.storage_key, context=context, effect="external", effect_state="unknown")
    with storage.db.write() as conn:
        conn.execute("INSERT INTO action_items VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (item.entry_id,item.idempotency_key,item.scope_key,item.tool_name,item.effect_state,item.phase,
             item.publish_state,item.revision,item.resource_ref,item.lease_expires_at,item.created_at,item.updated_at,item.model_dump_json()))
        conn.execute("INSERT INTO action_turns VALUES (?,?,?)", (scope.storage_key, "original-turn", json.dumps(context)))
    return storage, scope


def test_legacy_context_migrates_from_verified_session_without_changing_authorization(tmp_path):
    storage, scope = _legacy_database(tmp_path)
    migrated = RuntimeStorage.open(storage.db.path, extra_schema_dirs=(schema_directory(),))
    with migrated.db.read() as conn:
        payload = json.loads(conn.execute("SELECT payload_json FROM action_items").fetchone()[0])
        turn = json.loads(conn.execute("SELECT context_json FROM action_turns").fetchone()[0])
        assert conn.execute("SELECT 1 FROM schema_migrations WHERE version='010_action_invocation'").fetchone()
    context = ActionContext.model_validate(payload["context"])
    assert context.scope_key == scope.storage_key
    assert context.actor_id == "requester" and context.role == "owner"
    assert context.source_message_id == "original-authorization"
    assert context.plan_id == "original-plan" and context.step_id == "step"
    assert payload["idempotency_key"] == "business-key" and payload["effect_state"] == "unknown"
    assert turn == payload["context"] and "memory_identity" not in turn
    assert "scope_key" not in turn


def test_missing_identity_rolls_back_the_entire_migration(tmp_path):
    storage, _ = _legacy_database(tmp_path)
    with storage.db.write() as conn:
        payload = json.loads(conn.execute("SELECT payload_json FROM action_items").fetchone()[0])
        payload["context"]["session_id"] = "missing-session"
        conn.execute("UPDATE action_items SET payload_json=?", (json.dumps(payload),))
    with pytest.raises(ValueError, match="历史 Action"):
        RuntimeStorage.open(storage.db.path, extra_schema_dirs=(schema_directory(),))
    with storage.db.read() as conn:
        assert not conn.execute("SELECT 1 FROM schema_migrations WHERE version='010_action_invocation'").fetchone()
        assert "invocation" not in json.loads(conn.execute("SELECT payload_json FROM action_items").fetchone()[0])["context"]
