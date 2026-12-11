"""Default policies for scripts/answer_daily_memory_repair.py; frozen datasets remain in their source modules."""
from agent.types.config import PolicyConfig


class AnswerDailyMemoryRepairConfig(PolicyConfig):
    workers: int = 3
    main_automatic: bool = False
