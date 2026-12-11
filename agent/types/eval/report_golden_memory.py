"""Default policies for scripts/report_golden_memory.py; frozen datasets remain in their source modules."""
from agent.types.config import PolicyConfig


class ReportGoldenMemoryConfig(PolicyConfig):
    tiers: tuple[int, ...] = (0, 3, 6, 12, 20, 30)
