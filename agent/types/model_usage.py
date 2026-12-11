"""Provider usage is normalized once into token counts; raw usage is never stored."""
from __future__ import annotations

from collections.abc import Iterable


def _count(usage: dict, name):
    value = usage.get(name)
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def normalized_usage(usage: dict) -> tuple[int | None, int | None]:
    incoming = _count(usage, "prompt_tokens")
    if incoming is None:
        incoming = _count(usage, "input_tokens")
        if incoming is not None:
            incoming += sum(_count(usage, name) or 0 for name in ("cache_read_input_tokens", "cache_creation_input_tokens"))
    outgoing = _count(usage, "completion_tokens")
    return incoming, outgoing if outgoing is not None else _count(usage, "output_tokens")


def cached_input_tokens(usage: dict) -> int | None:
    """Input tokens the provider reports as cache reads; absent means unmeasured."""
    candidates = [_count(usage, "prompt_cache_hit_tokens"), _count(usage, "cache_read_input_tokens")]
    for name in ("prompt_tokens_details", "input_tokens_details"):
        details = usage.get(name)
        if isinstance(details, dict):
            candidates.append(_count(details, "cached_tokens"))
    return next((value for value in candidates if value is not None), None)


def cache_hit_rate(counts: Iterable[tuple[int | None, int | None]]) -> float | None:
    """Token-weighted cache reads over (input_token_count, cached_input_tokens); any unknown stays unknown."""
    cached_total = input_total = 0
    for incoming, cached in counts:
        if incoming is None or cached is None or cached > incoming:
            return None
        input_total += incoming
        cached_total += cached
    return cached_total / input_total if input_total else None
