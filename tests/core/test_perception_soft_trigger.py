"""Compaction uses only the input token count from the most recent main API call."""
from tests.perception_fakes import build_context
import json
from types import SimpleNamespace
import pytest
from agent.core.perception.perception_anchor import ModelAnchorBuilder
from agent.core.perception.perception_engine import PerceptionBuilder
from agent.types.conversation import Message, Session
from agent.types.model import ModelResponse
from agent.types.perception.anchor import AnchorConfig
from agent.types.perception.engine import PerceptionConfig
from agent.types.perception.snapshot import ContextBlock
from tests.anchor_fakes import DeterministicAnchorBuilder


def history(tokens=None, *, content="old", turns=5):
    session = Session()
    for index in range(turns):
        session.add_message(Message(role="user", content_text=f"{content}-{index}"))
        session.add_message(Message(role="assistant", content_text="ack"))
    session.last_input_tokens = tokens
    session.add_message(Message(role="user", content_text="continue"))
    return session


@pytest.mark.parametrize("tokens", [None])
def test_missing_or_invalid_input_usage_never_falls_back_to_text_estimation(tokens):
    builder = DeterministicAnchorBuilder()
    session = history(tokens, content="中文🙂" * 10000)
    result, result_anchor, result_verdicts, result_records, result_verdicts_updated = build_context(PerceptionBuilder(anchor_builder=builder, config=PerceptionConfig(anchor_config=AnchorConfig(compression_trigger_tokens=1))), session)
    assert not builder.requests and result_anchor is None
    assert len([m for m in result.messages if m["role"] == "user"]) == 6


def test_reported_input_at_threshold_compacts_complete_prefix_including_cache():
    builder = DeterministicAnchorBuilder()
    session = history(100)
    original = session.model_dump(mode="json")
    result, result_anchor, result_verdicts, result_records, result_verdicts_updated = build_context(PerceptionBuilder(anchor_builder=builder, config=PerceptionConfig(anchor_config=AnchorConfig(compression_trigger_tokens=100))), session)
    assert (result.metrics.anchor_status in {"created", "extended"}) and result_anchor.covered_turn_count == 3
    assert len(builder.requests) == 1
    assert {k: v for k, v in session.model_dump(mode="json").items() if k not in {"context_anchor", "context_verdicts"}} == {k: v for k, v in original.items() if k not in {"context_anchor", "context_verdicts"}}
    assert [m["content"] for m in result.messages if m["role"] == "user"] == ["old-3", "old-4", "continue"]


def test_latest_missing_usage_does_not_reuse_an_older_high_measurement():
    session = history(1000)
    session.add_message(Message(role="assistant", content_text="new response without usage"))
    session.last_input_tokens = None
    session.add_message(Message(role="user", content_text="continue again"))
    builder = DeterministicAnchorBuilder()
    result, result_anchor, result_verdicts, result_records, result_verdicts_updated = build_context(PerceptionBuilder(anchor_builder=builder, config=PerceptionConfig(anchor_config=AnchorConfig(compression_trigger_tokens=1))), session)
    assert not builder.requests and not (result.metrics.anchor_status in {"created", "extended"})


def test_large_tool_schema_does_not_change_input_usage_or_compaction_trigger():
    builder = DeterministicAnchorBuilder()
    schema = {"type": "function", "function": {"name": "huge", "description": "x" * 100000, "parameters": {}}}
    snapshot = SimpleNamespace(render=lambda: (ContextBlock(kind="tool_schemas", schemas=(schema,)),))
    result, result_anchor, result_verdicts, result_records, result_verdicts_updated = build_context(PerceptionBuilder(anchor_builder=builder, config=PerceptionConfig(anchor_config=AnchorConfig(compression_trigger_tokens=100))), history(99), snapshots=(snapshot,))
    assert result.tool_schemas == (schema,) and not builder.requests


def test_anchor_can_be_disabled_even_with_high_real_usage():
    builder = DeterministicAnchorBuilder()
    result, result_anchor, result_verdicts, result_records, result_verdicts_updated = build_context(PerceptionBuilder(anchor_builder=builder, config=PerceptionConfig(anchor_config=AnchorConfig(enabled=False, compression_trigger_tokens=1))), history(1000))
    assert not builder.requests and result_anchor is None


@pytest.mark.parametrize("field", ["compression_trigger_tokens", "output_token_limit"])
@pytest.mark.parametrize("value", [0, -1, True, 1.5])
def test_token_configuration_requires_positive_integers(field, value):
    with pytest.raises(ValueError):
        AnchorConfig(**{field: value})


@pytest.mark.parametrize("limit", [None, 100, 1500])
def test_anchor_api_output_limit_is_forwarded_without_local_output_measurement(limit):
    calls = []
    class Model:
        def chat(self, messages, tools=None, **kwargs):
            calls.append(kwargs)
            return ModelResponse(text=json.dumps(dict(intent=[], changes=[], decisions=[], next_steps=[], excluded=[])),
                                 usage={"prompt_tokens": 77, "completion_tokens": 12, "prompt_cache_hit_tokens": 50})
    builder = ModelAnchorBuilder(Model())
    builder({"constraints": {"max_tokens": limit}, "new_turns": []})
    assert calls[0].get("max_tokens") == limit
    call = builder.take_calls()[0]
    assert call.output_token_count == 12 and call.usage["prompt_cache_hit_tokens"] == 50
