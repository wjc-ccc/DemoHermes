"""应用装配的必要设置；模块内部策略不在这里逐项透传。"""
from __future__ import annotations
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from pydantic import BaseModel, ConfigDict, Field
from agent.types.channel import ChannelConfig
from agent.types.gateway import GatewayConfig


@dataclass(frozen=True)
class RuntimeConfig:
    workers: int | None = None
    use_memory: bool = True
    use_action: bool = True
    data_root: Path | None = None
    system_prompt_path: Path | None = None
    gateway_config: GatewayConfig | None = None
    channel_config: ChannelConfig | None = None

    @classmethod
    def from_dict(cls, values):
        from agent.types.config import config_from_mapping
        return config_from_mapping(cls, values)

    def __post_init__(self):
        from agent.types.config import positive_int
        if self.workers is not None:
            positive_int("workers", self.workers)
        for name in ("use_memory", "use_action"):
            if not isinstance(getattr(self, name), bool):
                raise ValueError(f"{name} 必须为 bool")
        for name, expected in (("gateway_config", GatewayConfig), ("channel_config", ChannelConfig)):
            value = getattr(self, name)
            if value is not None and not isinstance(value, expected):
                raise ValueError(f"{name} 必须为 {expected.__name__}")


class EnvironmentSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True)

    snapshot_id: str
    session_id: str
    turn_id: str
    captured_at: float
    cwd: str | None = None
    git: dict[str, Any] = Field(default_factory=dict)
    runtime: dict[str, Any] = Field(default_factory=dict)
    schema_version: int = 1
