"""Default policies for scripts/daily_memory_store.py; frozen datasets remain in their source modules."""
from agent.types.config import PolicyConfig


class DailyMemoryStoreConfig(PolicyConfig):
    dailystore_db_timeout: int = 60
    auditedmodel_context_tokens: int = 32768
