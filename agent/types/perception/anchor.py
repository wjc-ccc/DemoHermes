"""Anchor 历史压缩的全部策略参数；不依赖运行时实现。"""
from __future__ import annotations

from dataclasses import dataclass
import math


@dataclass(frozen=True)
class AnchorConfig:
    """触发、保留、分段、并发与生成重试使用同一份不可变配置。"""

    enabled: bool = True
    compression_trigger_tokens: int | None = 400_000
    keep_recent_turns: int = 2
    output_token_limit: int | None = None
    split_threshold_bytes: int = 16 * 1024
    split_min_turns: int = 3
    max_turns_per_part: int = 8
    max_workers: int = 3
    max_attempts: int = 2
    # 第 n 次尝试的输出上限为初始上限乘以 ratio ** (n - 1)。
    retry_output_ratio: float = 0.5

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ValueError("enabled 必须为布尔值")
        for name in ("compression_trigger_tokens", "output_token_limit"):
            value = getattr(self, name)
            if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value <= 0):
                raise ValueError(f"{name} 必须为正整数或 None")
        for name in ("split_threshold_bytes", "split_min_turns", "max_turns_per_part", "max_workers", "max_attempts"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} 必须为正整数")
        if isinstance(self.keep_recent_turns, bool) or not isinstance(self.keep_recent_turns, int) or self.keep_recent_turns < 0:
            raise ValueError("keep_recent_turns 必须是大于等于 0 的整数")
        ratio = self.retry_output_ratio
        if isinstance(ratio, bool) or not isinstance(ratio, (int, float)) or not math.isfinite(ratio) or not 0 < ratio <= 1:
            raise ValueError("retry_output_ratio 必须在 (0, 1] 内")
