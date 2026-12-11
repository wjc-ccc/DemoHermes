from __future__ import annotations
from agent.types.memory.mutation import MemoryMutationItem

from datetime import datetime, timezone

import pytest

from agent.types.memory.scope import IdentityScope
from agent.types.memory.items import UserMemoryItem, content_sha256
from agent.types.memory.source import TurnRecord
from agent.types.conversation import Message
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.core.storage.sqlite.memory_card_mutation import SqliteMemoryCardMutationService


def test_mutation_requires_existing_card_revision_and_scoped_source(tmp_path):
    storage = RuntimeStorage.open(tmp_path / "agent.db")
    scope = IdentityScope(tenant_id="cli", user_id="u1")
    other = IdentityScope(tenant_id="cli", user_id="u2")
    session = storage.sessions.get_or_create("slot", scope=scope)
    user = session.add_message(Message(
        message_id="m1", role="user", content_text="改成以后用英文回答",
        created_at=1000,
    ))
    storage.sessions.commit_turn(session, TurnRecord(
        turn_id="t1", session_id=session.session_id,
        user_message_id=user.message_id,
        started_at=1000, finished_at=1001, status="completed",
    ), scope=scope)
    claim = "以后用中文回答"
    card = storage.memory.put(UserMemoryItem(card_id="card-1",kind="stable_preference",scope_key=scope.storage_key,
        slot_key="stable_preference:assistant:response_language",payload=dict(subject="assistant",attribute="response_language",content=claim),keywords=("中文",)))
    service = SqliteMemoryCardMutationService(storage.db)
    payload = {"operation": "update", "card_id": card.card_id,
               "expected_revision": card.revision,
               "payload":{**card.payload,"content":"以后用英文回答"}}
    with storage.db.write() as conn:
        updated = service.apply(conn, scope, "m1", MemoryMutationItem.model_validate(payload))
    assert updated.card_id == card.card_id and updated.revision == 2
    with pytest.raises(Exception, match="正文"):
        with storage.db.write() as conn:
            service.apply(conn, scope, "m1", MemoryMutationItem.model_validate(payload))
    with pytest.raises(LookupError):
        with storage.db.write() as conn:
            service.apply(conn, other, "m1", MemoryMutationItem.model_validate({**payload, "expected_revision": 2}))
    with pytest.raises(ValueError, match="operation"):
        with storage.db.write() as conn:
            service.apply(conn, scope, "m1", MemoryMutationItem.model_validate({
                **payload, "operation": "set", "expected_revision": 2,
            }))

