"""Default policies for scripts/replay_daily_lifecycle_v2.py; frozen datasets remain in their source modules."""
from agent.types.config import PolicyConfig


class ReplayDailyLifecycleV2Config(PolicyConfig):
    main_max_workers: int = 3
