"""perception / judge 数据契约。"""
from __future__ import annotations
from typing import Protocol, Sequence
from pydantic import BaseModel, ConfigDict


class ContextJudgeRequest(BaseModel):
    """对一条历史工具结果的一次判官提问。"""

    model_config = ConfigDict(frozen=True)

    item_id: str
    goal: str
    call: str
    result_text: str  # 工具结果全文，不是首尾摘录或摘要。
    result_chars: int
    age_turns: int
    calls_since: int


class ContextJudgeResult(BaseModel):
    """判官对一条请求的回答；字段为 None 表示该题没有可信答案。"""

    model_config = ConfigDict(frozen=True)

    item_id: str
    kind: str | None = None
    still_needed: float | None = None


class ContextJudge(Protocol):
    """准入层依赖的唯一判官接口；结果顺序必须与请求一致。"""

    id: str

    def judge(
        self, requests: Sequence[ContextJudgeRequest]
    ) -> list[ContextJudgeResult]:
        """批量回答；整体失败时抛 ContextJudgeError。"""
        ...


from dataclasses import dataclass, field
import math
from pydantic import Field, model_validator
from agent.types.config import positive_int as _positive_int


@dataclass(frozen=True)
class JudgeConfig:
    """判官传输配置。不设置时沿用环境变量里的超时和批大小。"""

    timeout_seconds: float = 6.0
    batch_size: int = 4
    max_workers: int = 4
    error_detail_chars: int = 300
    kind_criteria: dict[str, str] = field(default_factory=lambda: {
        "error": "An error or failure message",
        "listing": "File names, search hits or a list of matches",
        "content": "Source code or document text",
        "log": "Build, test, command or progress output",
        "data": "Facts or values looked up for the task",
        "other": "Something else",
    })

    def __post_init__(self) -> None:
        if isinstance(self.timeout_seconds, bool) or not isinstance(self.timeout_seconds, (int, float)) or not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise ValueError("timeout_seconds 必须是正数")
        _positive_int("batch_size", self.batch_size)
        _positive_int("max_workers", self.max_workers)
        _positive_int("error_detail_chars", self.error_detail_chars)
        if "other" not in self.kind_criteria:
            raise ValueError("kind_criteria must include other")
