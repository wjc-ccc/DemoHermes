"""IdentityScope 的个人谓词和 storage_key 核对。"""
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.types.memory.items import UserMemoryItem, content_sha256
from agent.types.memory.scope import (
    IdentityScope, ScopeKeyMismatch, is_personal_scope, require_scope_key, scope_from_columns,
)
import pytest


def test_group_scope_is_not_personal_and_columns_must_match_storage_key():
    group = IdentityScope(tenant_id="feishu:chat:oc1")
    personal = IdentityScope(tenant_id="cli", user_id="u1")
    assert is_personal_scope(personal)
    assert not is_personal_scope(group)
    assert not is_personal_scope(None)
    assert scope_from_columns(
        organization_id=None, tenant_id="cli", user_id="u1", project_id=None,
        storage_key=personal.storage_key,
    ) == personal
    with pytest.raises(ScopeKeyMismatch):
        require_scope_key(personal, group.storage_key)


def test_cards_store_only_scope_key_and_scoped_read_cannot_cross_identity(tmp_path):
    from tests.memory.minimal_fixtures import card
    storage=RuntimeStorage.open(tmp_path/"agent.db");scope=IdentityScope(user_id="alice")
    item=card(storage,scope)
    assert storage.memory.get(item.card_id,scope_key=IdentityScope(user_id="bob").storage_key) is None
    with storage.db.read() as conn:
        columns={r[1] for r in conn.execute("PRAGMA table_info(memory_cards)")}
    assert not columns.intersection({"user_id","project_id","organization_id","tenant_id","scope_json"})
