"""Policy for the corresponding runtime module."""
from __future__ import annotations
from dataclasses import dataclass
from pydantic import Field, model_validator
from agent.types.config import PolicyConfig, PositiveInt


class FileToolsConfig(PolicyConfig):
    read_page_lines: PositiveInt = 2000
    glob_limit: PositiveInt = 100
    binary_probe_bytes: PositiveInt = 8192
    require_full_read: bool = True
    image_suffixes: frozenset[str] = frozenset((".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".tif", ".tiff"))
