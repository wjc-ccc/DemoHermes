"""Default policies for scripts/run_golden_cached_jev.py; frozen datasets remain in their source modules."""
from agent.types.config import PolicyConfig


class RunGoldenCachedJevConfig(PolicyConfig):
    prepare_context_tokens: int = 400000
    prepare_output_tokens: int = 1500
    prepare_max_tool_rounds: int = 2
    execute_max_tool_rounds: int = 2
    execute_max_iterations: int = 3
    workers_choices: tuple[int, ...] = (1, 2, 3)
    workers: int = 2
    preflight_mode: str = 'active'
    preflight_max_judged: int = 0
    preflight_enabled: bool = False
    execute_mode: str = 'active'
    execute_max_judged: int = 0
    execute_enabled: bool = False
    execute_model_retries: int = 0
