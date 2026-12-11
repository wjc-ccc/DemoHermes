"""Runtime policies for watch_golden_ablation.py."""
from agent.types.config import PolicyConfig


class WatchGoldenAblationConfig(PolicyConfig):
    main_poll_interval: int = 60
