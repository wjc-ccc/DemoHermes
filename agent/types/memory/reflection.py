"""Character-based evidence presentation for experience judgments."""
from agent.types.config import PolicyConfig, PositiveInt, NonNegativeInt


class MemoryReflectionConfig(PolicyConfig):
    goal_chars: PositiveInt = 1200
    evidence_chars: PositiveInt = 1200
    reason_chars: PositiveInt = 300
    prior_actions: NonNegativeInt = 3
    head_chars: NonNegativeInt = 180
    tail_chars: NonNegativeInt = 300
    terms: NonNegativeInt = 8
    before_match_chars: NonNegativeInt = 80
    after_match_chars: NonNegativeInt = 160
