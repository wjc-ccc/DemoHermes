import pytest

from agent.core.gateway.trace_modules import perception_summary
from agent.types.model_usage import cache_hit_rate, cached_input_tokens, normalized_usage


@pytest.mark.parametrize("usage, expected", [
    ({"prompt_tokens": 100, "prompt_cache_hit_tokens": 60}, 0.6),
    ({"prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": 60}}, 0.6),
    ({"input_tokens": 100, "input_tokens_details": {"cached_tokens": 60}}, 0.6),
    ({"input_tokens": 20, "cache_read_input_tokens": 60, "cache_creation_input_tokens": 20}, 0.6),
    ({"prompt_tokens": 100, "prompt_cache_hit_tokens": 60,
      "prompt_tokens_details": {"cached_tokens": 60}}, 0.6),
    ({"prompt_tokens": 100, "prompt_cache_hit_tokens": 0}, 0),
    ({"prompt_tokens": 100, "prompt_cache_hit_tokens": 100}, 1),
    ({"prompt_tokens": 100}, None),
    ({"prompt_tokens": 0, "prompt_cache_hit_tokens": 0}, None),
    ({"prompt_tokens": 100, "prompt_cache_hit_tokens": 101}, None),
    ({"prompt_tokens": 100, "prompt_cache_hit_tokens": -1}, None),
    ({"prompt_tokens": 100, "prompt_cache_hit_tokens": True}, None),
    ({"prompt_tokens": 100, "prompt_cache_hit_tokens": "60"}, None),
    ({}, None),
])
def test_cache_rate_uses_reported_input_and_cache_tokens(usage, expected):
    incoming, _outgoing = normalized_usage(usage)
    assert cache_hit_rate([(incoming, cached_input_tokens(usage))]) == expected


def test_trace_cache_rate_weights_main_attempts_across_builds_and_excludes_anchor():
    def call(incoming, cached, **extra):
        return {"purpose": extra.pop("purpose", "main"), "attempt": 1, "duration_ms": 1,
                "input_token_count": incoming, "output_token_count": 1, "cached_input_tokens": cached, **extra}

    first = call(100, 0, error_text="retry")
    second = call(300, 200)
    payload = {"trace_id": "turn", "builds": [
        {"iteration": 1, "calls": [first, call(None, None, purpose="anchor")]},
        {"iteration": 2, "calls": [second]},
    ]}
    assert perception_summary(payload)["cache_hit_rate"] == 0.5
    second["cached_input_tokens"] = None
    assert perception_summary(payload)["cache_hit_rate"] is None
    assert cache_hit_rate([]) is None
