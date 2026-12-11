"""Module policy defaults; values are validated and immutable."""
from __future__ import annotations
from dataclasses import dataclass
import math
from agent.types.config import positive_int as _positive_int, finite_number


def _non_negative_number(name, value):
    finite_number(name, value, inclusive=True)


@dataclass(frozen=True)
class MemoryScheduleConfig:
    """按尚未安排的完整轮次攒批；重置和退出可以显式刷新。"""

    automatic: bool = True
    batch_turns: int = 5
    idle_seconds: float = 60.0
    reflection_idle_seconds: float = 180.0

    def __post_init__(self) -> None:
        if not isinstance(self.automatic, bool):
            raise ValueError("automatic 必须是布尔值")
        _positive_int("batch_turns", self.batch_turns)
        _non_negative_number("reflection_idle_seconds",self.reflection_idle_seconds)
        if (isinstance(self.idle_seconds, bool) or not isinstance(self.idle_seconds, (int, float))
                or not math.isfinite(self.idle_seconds) or self.idle_seconds <= 0):
            raise ValueError("idle_seconds 必须是有限正数")
