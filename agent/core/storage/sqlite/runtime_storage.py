"""The only application entry point that initializes SQLite."""
from .database import Database, connect
from .migrations import migrate
from .observe_queries import ObserveQueries
from .session_store import SqliteSessionStore, SqliteSessionArchiveReader
from .execution_store import SqliteExecutionStore
from .perception_trace_store import SqlitePerceptionTraceStore
from .memory_jobs import SqliteMemoryJobs
from .memory_store import SqliteMemoryStore
from .document_registry import SqliteDocumentRegistry
from .memory_trace_store import SqliteMemoryTraceStore
from .audit_store import SqliteAuditStore
from .memory_review_committer import SqliteMemoryReviewCommitter
from .memory_review_scheduler import SqliteMemoryReviewScheduler
from .memory_card_mutation import SqliteMemoryCardMutationService
from .eval_store import SqliteEvalStore


class RuntimeStorage:
    @classmethod
    def open(
        cls,
        db_path,
        *,
        id_factory=None,
        extra_schema_dirs=(),
        memory_schedule_config=None,
        experience_config=None,
        memory_review_config=None,
        storage_config=None,
        memory_validation_config=None,
        memory_evidence_config=None,
        observability_config=None,
        memory_reflection_config=None,
    ):
        database = Database(db_path, config=storage_config)
        conn = connect(database.path, config=database.config)
        try:
            migrate(conn, extra_schema_dirs=extra_schema_dirs)
        finally:
            conn.close()
        return cls(
            database,
            id_factory=id_factory,
            memory_schedule_config=memory_schedule_config,
            experience_config=experience_config, memory_review_config=memory_review_config, memory_validation_config=memory_validation_config, memory_evidence_config=memory_evidence_config, observability_config=observability_config, memory_reflection_config=memory_reflection_config,
        )

    def __init__(
        self,
        database,
        *,
        id_factory=None,
        memory_schedule_config=None,
        experience_config=None,
        memory_review_config=None,
        storage_config=None,
        memory_validation_config=None,
        memory_evidence_config=None,
        observability_config=None,
        memory_reflection_config=None,
    ):
        self.db = database
        self.observe = ObserveQueries(database, config=observability_config)
        self.executions = SqliteExecutionStore(database)
        self.perception_traces = SqlitePerceptionTraceStore(database)
        self.request_contexts = self.perception_traces
        self.memory_jobs = SqliteMemoryJobs(database, config=experience_config, review_config=memory_review_config, reflection_config=memory_reflection_config)
        self.review_scheduler = SqliteMemoryReviewScheduler(
            database,
            config=memory_schedule_config,
        )
        from agent.core.memory.memory_validator import MemoryValidator
        self.card_mutations = SqliteMemoryCardMutationService(database, validator=MemoryValidator(config=memory_validation_config), evidence_config=memory_evidence_config)
        self.sessions = SqliteSessionStore(
            database,
            executions=self.executions,
            memory_jobs=self.memory_jobs,
            id_factory=id_factory,
            review_scheduler=self.review_scheduler,
            card_mutator=self.card_mutations,
        )
        self.archive = SqliteSessionArchiveReader(database)
        self.memory = SqliteMemoryStore(database)
        self.documents = SqliteDocumentRegistry(database)
        self.memory_traces = SqliteMemoryTraceStore(database)
        self.audit = SqliteAuditStore(database, config=observability_config)
        self.review_committer = SqliteMemoryReviewCommitter(database, evidence_config=memory_evidence_config)
        self.evals = SqliteEvalStore(database)
