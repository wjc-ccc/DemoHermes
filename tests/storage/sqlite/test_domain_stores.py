"""最小卡片正文和来源的数据库往返。"""
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.types.memory.scope import IdentityScope
from tests.memory.minimal_fixtures import card


def test_user_memory_store_preserves_payload_keywords_and_identity(tmp_path):
    storage=RuntimeStorage.open(tmp_path/"agent.db");scope=IdentityScope(user_id="alice")
    item=card(storage,scope,source="original")
    restored=RuntimeStorage.open(storage.db.path).memory.get(item.card_id)
    assert restored==item
    assert restored.source_refs[0].source_id=="original" and restored.scope_key==scope.storage_key
