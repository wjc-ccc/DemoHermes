"""Perception assembly and compression policy."""
from __future__ import annotations
from dataclasses import dataclass, field
from agent.types.perception.anchor import AnchorConfig


@dataclass(frozen=True)
class PerceptionConfig:
    """Only provider-reported input usage can trigger automatic compaction.

    The threshold is a policy, never a locally measured request-size limit.
    Output limits are sent directly to the model API.
    """

    anchor_config: AnchorConfig = field(default_factory=AnchorConfig)
    output_token_limit: int | None = None
    p0_kinds: frozenset[str] = frozenset(("system_prompt", "skill", "ephemeral", "memory_manual"))
    p1_kinds: frozenset[str] = frozenset()
    snapshot_order: tuple[str, ...] = ("memory_manual", "skill")
    tool_fail_prefix: str = "工具执行失败"

    def __post_init__(self):
        if not isinstance(self.anchor_config, AnchorConfig):
            raise ValueError("anchor_config 必须为 AnchorConfig")
        value = self.output_token_limit
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value <= 0):
            raise ValueError("output_token_limit 必须为正整数或 None")
