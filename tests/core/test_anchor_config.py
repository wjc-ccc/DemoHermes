"""Anchor 配置通过实际分段、模型请求和 Perception/Runtime 链路生效。"""
from tests.perception_fakes import build_context
from threading import Barrier, Lock

import pytest

from agent.core.perception.errors import AnchorBuildError
from agent.core.perception.perception_anchor import ModelAnchorBuilder, _split_anchor_turns
from agent.core.perception.perception_engine import PerceptionBuilder
from agent.core.runtime import build_runtime
from agent.types.perception.anchor import AnchorConfig
from agent.types.perception.engine import PerceptionConfig
from agent.types.runtime import RuntimeConfig
from tests.anchor_fakes import DeterministicAnchorBuilder
from tests.core.test_anchor_pipeline import _Model, _echo, _payload, _phase, _turns
from tests.core.test_perception_compress import _history


@pytest.mark.parametrize("field", [
    "compression_trigger_tokens", "output_token_limit", "split_threshold_bytes",
    "split_min_turns", "max_turns_per_part", "max_workers", "max_attempts",
])
@pytest.mark.parametrize("value", [0, -1, True, 1.5])
def test_anchor_rejects_invalid_integer_limits(field, value):
    with pytest.raises(ValueError):
        AnchorConfig(**{field: value})


@pytest.mark.parametrize("options", [
    {"enabled": 1}, {"keep_recent_turns": -1}, {"keep_recent_turns": True},
    {"keep_recent_turns": 1.5}, *({"retry_output_ratio": value} for value in
        (0, -0.5, 1.1, True, float("nan"), float("inf"))),
])
def test_anchor_rejects_invalid_policy_values(options):
    with pytest.raises(ValueError):
        AnchorConfig(**options)


@pytest.mark.parametrize("value", [0, -1, True, 1.5])
def test_main_model_output_limit_is_still_validated(value):
    with pytest.raises(ValueError):
        PerceptionConfig(output_token_limit=value)


def test_split_size_and_minimum_turns_control_actual_model_phases():
    turns = _turns(3)
    for config, split in (
        (AnchorConfig(split_threshold_bytes=1), True),
        (AnchorConfig(split_threshold_bytes=1_000_000), False),
        (AnchorConfig(split_threshold_bytes=1, split_min_turns=4), False),
    ):
        model = _Model()
        ModelAnchorBuilder(model, config=config)(_payload(turns))
        assert (model.calls[-1]["phase"] == "merge") is split
        assert (model.calls[0]["phase"] == "extract") is split


@pytest.mark.parametrize("cap", [1, 2, 3, 5, 8])
def test_custom_segment_caps_keep_complete_nonempty_turns(cap):
    config = AnchorConfig(split_threshold_bytes=1, split_min_turns=1, max_turns_per_part=cap)
    for count in range(1, 40):
        turns = _turns(count)
        parts = _split_anchor_turns(turns, config)
        assert all(1 <= len(part) <= cap for part in parts)
        assert [turn for part in parts for turn in part] == turns


@pytest.mark.parametrize("workers", [1, 2, 4])
def test_configured_worker_count_controls_parallel_extraction(workers):
    barrier = Barrier(workers, timeout=5)
    lock = Lock()
    entered = active = peak = 0

    def handler(text):
        nonlocal entered, active, peak
        if _phase(text) != "extract":
            return _echo(text)
        with lock:
            entered += 1
            first_workers = entered <= workers
            active += 1
            peak = max(peak, active)
        try:
            if first_workers:
                barrier.wait()
            return _echo(text)
        finally:
            with lock:
                active -= 1

    config = AnchorConfig(split_threshold_bytes=1, max_turns_per_part=1, max_workers=workers)
    model = _Model(handler)
    ModelAnchorBuilder(model, config=config)(_payload(_turns(8)))
    assert peak == workers
    assert len(model.calls) == 9


@pytest.mark.parametrize("attempts", [1, 3])
def test_configured_attempt_count_controls_raw_fallback_and_metrics(attempts):
    calls = []

    def fail(payload):
        calls.append(payload)
        raise AnchorBuildError("anchor_model_error", "offline")

    config = AnchorConfig(compression_trigger_tokens=1, max_attempts=attempts)
    result, result_anchor, result_verdicts, result_records, result_verdicts_updated = build_context(PerceptionBuilder(anchor_builder=fail, config=PerceptionConfig(anchor_config=config)), _history([("u1", "a1"), ("u2", "a2"), ("u3", "a3")]))
    assert len(calls) == result.metrics.anchor_builder_attempts == attempts
    assert result.metrics.anchor_status == "raw_fallback"
    assert any(message.get("content") == "u1" for message in result.messages)


@pytest.mark.parametrize("limit, expected", [(96, [96, 24, 6]), (1, [1, 1, 1]), (None, [None, None, None])])
def test_retry_output_ratio_and_limit_reach_each_builder_attempt(limit, expected):
    calls = []
    valid = DeterministicAnchorBuilder()

    def retry(payload):
        calls.append(payload)
        if len(calls) < 3:
            raise AnchorBuildError("anchor_output_invalid", "retry")
        return valid(payload)

    config = AnchorConfig(compression_trigger_tokens=1, output_token_limit=limit,
                          max_attempts=3, retry_output_ratio=0.25)
    result, result_anchor, result_verdicts, result_records, result_verdicts_updated = build_context(PerceptionBuilder(anchor_builder=retry, config=PerceptionConfig(anchor_config=config)), _history([("u1", "a1"), ("u2", "a2"), ("u3", "a3")]))
    assert [payload["constraints"]["max_tokens"] for payload in calls] == expected
    assert result.metrics.anchor_builder_attempts == 3
    assert (result.metrics.anchor_status in {"created", "extended"})


def test_model_adapter_uses_configured_output_limit_when_payload_omits_it():
    model = _Model()
    payload = _payload(_turns(1))
    payload["constraints"].pop("max_tokens")
    ModelAnchorBuilder(model, config=AnchorConfig(output_token_limit=73))(payload)
    assert model.calls[0]["options"]["max_tokens"] == 73


def test_perception_shares_anchor_config_with_its_model_adapter():
    model = _Model()
    anchor = AnchorConfig(compression_trigger_tokens=1, keep_recent_turns=1,
                          output_token_limit=64, split_threshold_bytes=1,
                          split_min_turns=1, max_turns_per_part=1, max_workers=2)
    perception = PerceptionBuilder(config=PerceptionConfig(anchor_config=anchor),
                                   anchor_builder=ModelAnchorBuilder(model, config=anchor))
    assert perception.config.anchor_config is anchor
    assert perception._anchor_builder.config is anchor
    session = _history([(f"TURN {i} SESSION runtime", "ack") for i in range(6)])
    result, result_anchor, _, _, _ = build_context(perception, session)
    assert result_anchor.covered_turn_count == 5
    assert [call["phase"] for call in model.calls].count("extract") == 5
    assert model.calls[-1]["phase"] == "merge"
    assert all(call["options"]["max_tokens"] == 64 for call in model.calls)
    assert result.metrics.compression_trigger_tokens == 1
