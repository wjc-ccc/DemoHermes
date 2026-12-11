"""Default policies for scripts/run_golden_ablation.py; frozen datasets remain in their source modules."""
from agent.types.config import PolicyConfig


class RunGoldenAblationConfig(PolicyConfig):
    workers_choices: tuple[int, ...] = (1, 2, 3)
    workers: int = 2
    context_tokens: int = 400000
    output_tokens: int = 1500
    max_tool_rounds_choices: tuple[int, ...] = (0, 1, 2, 3)
    max_tool_rounds: int = 2
    frozen_config_mode: str = 'active'
    preflight_mode: str = 'off'
    preflight_enabled: bool = False
