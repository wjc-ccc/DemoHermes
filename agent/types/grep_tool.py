"""Policy for the corresponding runtime module."""
from __future__ import annotations
from dataclasses import dataclass
from pydantic import Field, model_validator
from agent.types.config import PolicyConfig, PositiveInt, PositiveFloat


class GrepConfig(PolicyConfig):
    timeout_seconds: PositiveFloat = 110.0
    binary_probe_bytes: PositiveInt = 8192
    type_globs: dict[str, tuple[str, ...]] = Field(default_factory=lambda: {
        "py": ("*.py",), "python": ("*.py",), "js": ("*.js", "*.jsx"),
        "ts": ("*.ts", "*.tsx"), "tsx": ("*.tsx",), "rust": ("*.rs",),
        "rs": ("*.rs",), "go": ("*.go",), "md": ("*.md",), "json": ("*.json",),
        "yaml": ("*.yml", "*.yaml"), "yml": ("*.yml", "*.yaml"), "toml": ("*.toml",),
        "html": ("*.html", "*.htm"), "css": ("*.css",), "sh": ("*.sh",), "ps1": ("*.ps1",),
    })
