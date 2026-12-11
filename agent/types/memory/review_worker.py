"""Module policy defaults; values are validated and immutable."""
from __future__ import annotations
from dataclasses import dataclass
from agent.types.config import positive_int as _positive_int, finite_number


def _non_negative_number(name, value):
    finite_number(name, value, inclusive=True)


@dataclass(frozen=True)
class MemoryReviewConfig:
    """后台提炼作业的重试。租约、续租、轮询和退出等待。"""

    error_detail_chars: int = 500
    max_attempts: int = 3
    backoff_seconds: float = 60.0
    lease_seconds: float = 30.0
    renewal_ratio: float = 1 / 3
    poll_interval: float = 0.5
    shutdown_grace: float = 5.0

    def __post_init__(self) -> None:
        _positive_int("error_detail_chars", self.error_detail_chars)
        _positive_int("max_attempts", self.max_attempts)
        from agent.types.config import finite_number
        _non_negative_number("backoff_seconds", self.backoff_seconds)
        for name in ("lease_seconds", "poll_interval", "shutdown_grace", "renewal_ratio"):
            finite_number(name, getattr(self, name))
        if self.renewal_ratio >= 1:
            raise ValueError("renewal_ratio must be < 1")
