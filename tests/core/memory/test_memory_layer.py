from __future__ import annotations

import pytest

from agent.types.memory.layers import MemoryLayer, authority_rank
from agent.types.memory.scope import IdentityScope
from agent.types.memory.items import UserMemoryItem, content_sha256


def test_five_layers_have_stable_authority_order() -> None:
    assert [authority_rank(layer) for layer in MemoryLayer] == [0, 1, 2, 3, 4]


def test_item_type_is_checked_by_layer() -> None:
    content = "用户偏好中文回答"
    item = UserMemoryItem(card_id="m-1",kind="stable_preference",scope_key=IdentityScope(user_id="u-1").storage_key,
        slot_key="stable_preference:assistant:response_language",payload=dict(subject="assistant",attribute="response_language",content=content),keywords=("中文",))
    assert "layer" not in item.model_fields

    with pytest.raises(ValueError, match="kind"):
        UserMemoryItem(**{**item.model_dump(), "kind": "goal"})
