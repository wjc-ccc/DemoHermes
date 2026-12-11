"""Default policies for scripts/daily_memory_reporting.py; frozen datasets remain in their source modules."""
from agent.types.config import PolicyConfig


class DailyMemoryReportingConfig(PolicyConfig):
    recall_arms: tuple[int, ...] = (0, 5, 10, 15, 20, 30)
    collect_pool_automatic: bool = False
