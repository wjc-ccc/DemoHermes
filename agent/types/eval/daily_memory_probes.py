"""Runtime policies for daily_memory_probes.py."""
from agent.types.config import PolicyConfig


class DailyMemoryProbesConfig(PolicyConfig):
    run_display_probes_automatic: bool = False
