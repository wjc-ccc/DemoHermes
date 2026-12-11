"""主循环配置。每个可调类别只有一个 XxxConfig，这里是 LoopConfig。"""
from __future__ import annotations

from dataclasses import dataclass


def _positive_int(name: str, value: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} 必须为正整数")


def _non_negative_int(name: str, value: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} 必须是大于等于 0 的整数")


@dataclass(frozen=True)
class LoopConfig:
    """一次用户回合里主模型的迭代和重试配置。"""

    max_iterations: int = 1000
    model_retries: int = 2
    agent_id: str = "main"
    retry_backoff_seconds: float = 0.5
    preview_chars: int = 100

    def __post_init__(self) -> None:
        if not isinstance(self.agent_id, str) or not self.agent_id.strip():
            raise ValueError("agent_id 不能为空")
        from agent.types.config import finite_number
        finite_number("retry_backoff_seconds", self.retry_backoff_seconds, inclusive=True)
        _positive_int("preview_chars", self.preview_chars)
        _positive_int("max_iterations", self.max_iterations)
        _non_negative_int("model_retries", self.model_retries)
