"""Policy for the corresponding runtime module."""
from __future__ import annotations
from dataclasses import dataclass
from pydantic import Field, model_validator
from agent.types.config import PolicyConfig, PositiveInt, PositiveFloat


class BashConfig(PolicyConfig):
    inline_chars: PositiveInt = 30000
    preview_chars: PositiveInt = 2000
    default_timeout_ms: PositiveInt = 120000
    max_timeout_ms: PositiveInt = 600000
    stop_timeout: PositiveFloat = 5.0

    @model_validator(mode="after")
    def valid_timeouts(self):
        if self.default_timeout_ms > self.max_timeout_ms:
            raise ValueError("default_timeout_ms must not exceed max_timeout_ms")
        return self
