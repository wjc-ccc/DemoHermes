"""Default policies for scripts/replay_daily_memory_v2.py; frozen datasets remain in their source modules."""
from agent.types.config import PolicyConfig


class ReplayDailyMemoryV2Config(PolicyConfig):
    workers: int = 3
