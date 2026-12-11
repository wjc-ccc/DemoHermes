"""Module policy defaults; values are validated and immutable."""
from __future__ import annotations
from dataclasses import dataclass
import math
from agent.types.config import positive_int as _positive_int, finite_number




@dataclass(frozen=True)
class MemoryExperienceConfig:
    """经验效用、异步评判与向量缓存共用的策略。"""

    enabled: bool = True
    maturity_prior: float = 3.0
    maturity_weight: float = 0.5
    minimum_decisive_count: int = 5
    disable_maturity_threshold: float = -0.25
    unused_threshold: int = 5
    unused_weight: float = 0.75
    embedding_batch_size: int = 8
    embedding_timeout_seconds: float = 10.0
    embedding_max_dimensions: int = 65536
    judge_batch_size: int = 3
    judge_min_probability: float = 0.6
    embedding_max_attempts: int = 3
    embedding_backoff_seconds: float = 60.0
    embedding_backoff_multiplier: float = 2.0

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ValueError("enabled 必须是布尔值")
        for name in ("minimum_decisive_count", "unused_threshold",
                     "embedding_batch_size", "embedding_max_dimensions", "judge_batch_size", "embedding_max_attempts"):
            _positive_int(name, getattr(self, name))
        for name in ("maturity_prior", "maturity_weight", "disable_maturity_threshold", "unused_weight"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError(f"{name} 必须是有限数值")
        from agent.types.config import finite_number
        finite_number("embedding_backoff_seconds", self.embedding_backoff_seconds)
        finite_number("embedding_backoff_multiplier", self.embedding_backoff_multiplier)
        finite_number("embedding_timeout_seconds", self.embedding_timeout_seconds)
        finite_number("judge_min_probability", self.judge_min_probability)
        if self.judge_min_probability > 1:
            raise ValueError("judge_min_probability must be <= 1")
        if self.maturity_prior <= 0 or not 0 <= self.maturity_weight <= 1:
            raise ValueError("成熟度先验必须为正数，权重必须在0到1之间")
        if not -1 <= self.disable_maturity_threshold <= 0:
            raise ValueError("成熟度停用门槛超出范围")
        if not 0 < self.unused_weight <= 1:
            raise ValueError("未采纳权重必须在0到1之间")


def experience_model_key(model) -> str:
    """经验收益按受指导的主模型隔离，判官身份另存在判定结果中。"""
    return f"{getattr(model, 'name', type(model).__name__)}:{getattr(model, 'model_name', '')}"
