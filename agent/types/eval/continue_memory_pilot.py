"""Default policies for scripts/continue_memory_pilot.py; frozen datasets remain in their source modules."""
from agent.types.config import PolicyConfig


class ContinueMemoryPilotConfig(PolicyConfig):
    continue_run_max_workers: int = 2
