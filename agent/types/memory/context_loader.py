"""Module policy defaults; values are validated and immutable."""
from __future__ import annotations
from dataclasses import dataclass
from agent.types.config import positive_int as _positive_int, finite_number




@dataclass(frozen=True)
class MemoryContextConfig:
    """每轮注入模型的经验条数。卡片本身仍按需检索，不整库常驻。"""

    directory: str = "memory"
    experience_limit: int = 3
    project_filenames: tuple[str, ...] = ("project.md", "AGENTS.md", "CLAUDE.md")
    policy_filenames: tuple[str, ...] = ("POLICY.md",)

    def __post_init__(self) -> None:
        _positive_int("experience_limit", self.experience_limit, minimum=0)
