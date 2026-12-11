"""perception / admission 数据契约。"""
from __future__ import annotations
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator


AdmissionMode = Literal["off", "shadow", "active"]


AdmissionAction = Literal["keep", "trim", "defer"]


class AdmissionBand(BaseModel):
    """用量达到 usage 后生效的一档阈值：score<=defer_below 移出，<trim_below 裁剪。"""

    model_config = ConfigDict(frozen=True)

    usage: float = Field(ge=0.0, le=1.0)
    defer_below: float = Field(ge=0.0, le=1.0)
    trim_below: float = Field(ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _ordered(self) -> "AdmissionBand":
        """defer 必须比 trim 更严。"""
        if self.defer_below > self.trim_below:
            raise ValueError("defer_below 不能大于 trim_below")
        return self


_DEFAULT_BANDS = (
    AdmissionBand(usage=0.0, defer_below=0.15, trim_below=0.50),
    AdmissionBand(usage=0.30, defer_below=0.25, trim_below=0.60),
    AdmissionBand(usage=0.50, defer_below=0.35, trim_below=0.70),
)


### admission的策略 如何设定admit的处理参数（包含jev参数 和 处理字段参数）
class AdmissionConfig(BaseModel):
    """准入配置：开关、档位、裁剪长度，以及判官与相关度的混合权重。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    mode: AdmissionMode = "off"
    # 按 usage 升序；默认从 0 开始，每次构建都判断新候选，用量只调整裁剪力度。
    bands: tuple[AdmissionBand, ...] = _DEFAULT_BANDS
    # 短于该字数的工具结果不值得判。
    min_chars: int = Field(default=2000, ge=1)
    # 至少隔这么多个 user 轮次才可判；1 表示只判此前的轮次。
    min_age_turns: int = Field(default=1, ge=1)
    # trim 保留的首尾各多少字。
    edge_chars: int = Field(default=600, ge=1)
    # 单次构建最多送判的条目数，按字数从大到小。
    max_judged: int = Field(default=24, ge=0)
    # 当前 Agent 是否注册了 memory_read；没有时占位符改为提示重新执行。
    readback: bool = True
    # 有判官：judge_weight * 仍需要的概率 + (1 - judge_weight) * 相关度。
    judge_weight: float = Field(default=0.8, ge=0.0, le=1.0)
    trim_min_saving: int = Field(default=200, ge=0)
    min_kind_probability: float = Field(default=0.5, gt=0.0, le=1.0)

    common_terms: frozenset[str] = frozenset({
        "src", "lib", "test", "tests", "index", "main", "packages", "node_modules",
        "dist", "build", "true", "false", "null", "none", "grep", "find", "cat",
        "head", "tail", "echo", "bash", "read", "edit", "write", "with", "from",
        "this", "that", "the", "and", "json", "path", "file", "query",
    })
    max_terms: int = Field(default=16, ge=1)
    live_text_chars: int = Field(default=4000, ge=1)
    call_chars: int = Field(default=160, ge=1)
    term_source_chars: int = Field(default=400, ge=1)
    min_term_chars: int = Field(default=3, ge=1)
    neutral_relevance: float = Field(default=0.5, ge=0, le=1)

    @model_validator(mode="after")
    def _sorted_bands(self) -> "AdmissionConfig":
        """档位必须按用量严格升序。"""
        usages = [band.usage for band in self.bands]
        if usages != sorted(set(usages)):
            raise ValueError("bands 必须按 usage 严格升序")
        return self


AdmissionPolicy = AdmissionConfig
