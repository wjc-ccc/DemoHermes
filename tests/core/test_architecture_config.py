"""架构超参数可以改切块、压缩比例和调用前估算，默认值保持原行为。"""
import pytest

from agent.types.memory.extractor import MemoryExtractionConfig
from agent.types.memory.review_worker import MemoryReviewConfig
from agent.core.memory.memory_extractor import MemoryExtractor
from agent.types.perception.anchor import AnchorConfig
from agent.types.perception.engine import PerceptionConfig
from agent.types.runtime import RuntimeConfig
from tests.memory.extraction_fixtures import EmptyCards




def test_runtime_accepts_architecture_configs():
    extraction = MemoryExtractionConfig()
    review = MemoryReviewConfig(max_attempts=1)
    perception = PerceptionConfig()
    assert extraction.fragment_max_chars == 8192
    assert review.max_attempts == 1
    assert perception.anchor_config.compression_trigger_tokens == 400_000
    with pytest.raises(TypeError):
        RuntimeConfig(memory_extraction_config=extraction)


def test_invalid_architecture_values_are_rejected():
    from agent.types.memory.context_loader import MemoryContextConfig
    with pytest.raises(ValueError):
        MemoryExtractionConfig(fragment_max_chars=0)
    with pytest.raises(ValueError):
        MemoryContextConfig(experience_limit=-1)
    with pytest.raises(ValueError):
        PerceptionConfig(anchor_config=AnchorConfig(compression_trigger_tokens=0))


def test_fragment_width_follows_extraction_config():
    from agent.core.memory.memory_extractor import _source_fragments

    source = {
        "turn_id": "t1", "session_id": "s1", "user_message_id": "m1", "occurred_at": 1,
        "turn_ref": "T1", "session_ref": "S1",
        "user_text": "甲" * 300, "assistant": [], "tools": [],
    }
    fragments = _source_fragments(
        source,
        config=MemoryExtractionConfig(fragment_max_chars=80),
    )
    assert [(item["offset"], len(item["user_text"])) for item in fragments] == [
        (0, 80), (70, 80), (140, 80), (210, 80), (280, 20),
    ]




def test_memory_schedule_uses_fixed_batches_and_idle_timeout():
    from agent.types.memory.review_scheduler import MemoryScheduleConfig
    schedule = MemoryScheduleConfig()
    assert schedule.automatic is True and schedule.batch_turns == 5 and schedule.idle_seconds == 60
    for options in ({"automatic": 1}, {"batch_turns": 0}, {"idle_seconds": float("nan")}, {"idle_seconds": 0}):
        with pytest.raises(ValueError):
            MemoryScheduleConfig(**options)


def test_admission_config_holds_the_score_mix():
    from agent.types.perception.admission import AdmissionConfig, AdmissionPolicy

    default = AdmissionConfig()
    assert default.judge_weight == 0.8
    assert AdmissionPolicy is AdmissionConfig
    judge_only = AdmissionConfig(judge_weight=1)
    assert judge_only.judge_weight == 1
    with pytest.raises(ValueError):
        AdmissionConfig(min_kind_probability=0)


@pytest.mark.parametrize("removed", ["judge_head_chars", "prior_weight", "prior_log",
    "stale_rules_enabled", "path_keys", "read_markers", "write_markers"])
def test_admission_rejects_removed_truncation_and_fallback_settings(removed):
    from agent.types.perception.admission import AdmissionConfig
    with pytest.raises(ValueError):
        AdmissionConfig(**{removed: 1})
