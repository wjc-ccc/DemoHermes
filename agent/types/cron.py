"""Scheduler and notification routing policies."""
from agent.types.config import PolicyConfig, PositiveFloat


class CronConfig(PolicyConfig):
    users_directory: str = "users"
    interval: PositiveFloat = 30.0
    shutdown_timeout: PositiveFloat = 5.0
    no_push_channels: frozenset[str] = frozenset(("frontier", "cli"))
    notify_toolset: str = "notify"
