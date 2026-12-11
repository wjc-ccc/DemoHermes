"""Policy for the corresponding runtime module."""
from __future__ import annotations
from dataclasses import dataclass
from pydantic import Field, model_validator
from agent.types.config import PolicyConfig, PositiveInt, PositiveFloat


class WechatConfig(PolicyConfig):
    request_timeout: PositiveFloat = 15.0
    poll_timeout: PositiveFloat = 40.0
    text_chunk_chars: PositiveInt = 2000
    session_expired_sleep: PositiveFloat = 600.0
    failure_threshold: PositiveInt = 3
    retry_delay: PositiveFloat = 2.0
    repeated_failure_delay: PositiveFloat = 30.0
    media_domains: tuple[str, ...] = ("weixin.qq.com", "weixin.com", "qq.com", "qpic.cn", "qlogo.cn")
