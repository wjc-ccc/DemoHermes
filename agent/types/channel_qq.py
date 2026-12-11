"""Policy for the corresponding runtime module."""
from __future__ import annotations
from dataclasses import dataclass
from pydantic import Field, model_validator
from agent.types.config import PolicyConfig, PositiveInt, PositiveFloat


class QQConfig(PolicyConfig):
    reconnect_backoff: tuple[PositiveFloat, ...] = (2.0, 5.0, 10.0, 30.0, 60.0)
    max_reconnect_attempts: PositiveInt = 100
    token_lifetime: PositiveFloat = 7200.0
    token_refresh_margin: PositiveFloat = 60.0
    heartbeat_interval: PositiveFloat = 41.25
    heartbeat_ratio: PositiveFloat = 0.8
    minimum_heartbeat_interval: PositiveFloat = 1.0
    hello_timeout: PositiveFloat = 60.0
    media_domains: tuple[str, ...] = ("qq.com", "qq.com.cn", "gtimg.cn", "qpic.cn")

    @model_validator(mode="after")
    def valid_backoff(self):
        if not self.reconnect_backoff or self.heartbeat_ratio > 1:
            raise ValueError("backoff must be nonempty and heartbeat_ratio <= 1")
        return self
