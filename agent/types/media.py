"""Policy for the corresponding runtime module."""
from __future__ import annotations
from pathlib import Path
from dataclasses import dataclass
from pydantic import Field, model_validator
from agent.types.config import PolicyConfig, PositiveInt, PositiveFloat


class MediaConfig(PolicyConfig):
    root: Path | None = None
    max_bytes: PositiveInt = 20 * 1024 * 1024
    timeout_seconds: PositiveFloat = 30.0
    filename_chars: PositiveInt = 100
    image_mimes: frozenset[str] = frozenset(("image/jpeg", "image/png", "image/webp", "image/gif"))
