"""记忆模块：冻结上下文、公开工具、记录曝光，并拥有后台和事务写入流程。"""
from __future__ import annotations
from pathlib import Path
from agent.core.storage.sqlite.markdown_documents import MarkdownDocuments
from agent.core.storage.sqlite.memory_retrieval import MemoryRetriever
from agent.types.memory.context_loader import MemoryContextConfig
from agent.types.memory.review_worker import MemoryReviewConfig
from agent.types.memory.experience import MemoryExperienceConfig, experience_model_key
from .memory_batch_reviewer import MemoryBatchReviewer
from .memory_context_loader import MemoryContextLoader
from .memory_extractor import MemoryExtractor
from .memory_review_worker import MemoryReviewWorker
from .memory_validator import MemoryValidator
from .commit import MemoryTurnCommitter


class Memory:
    def __init__(self, storage, model_registry, *, root: Path, project_root: Path):
        self._storage = storage
        self._models = model_registry
        self._root = Path(root)
        self._project_root = Path(project_root)
        self._assemble()

    def _assemble(self):
        storage = self._storage
        experience_config = MemoryExperienceConfig()
        self._root.mkdir(parents=True, exist_ok=True)
        try:
            memory_model = self._models.get()
        except Exception:
            memory_model = None
        if memory_model is not None and experience_config.enabled:
            storage.memory_jobs.activate_model(experience_model_key(memory_model))
        extractor = MemoryExtractor(
            memory_model,
            storage.memory,
        )
        context_cfg = MemoryContextConfig()
        project_books = tuple(
            path
            for path in (self._project_root / name for name in context_cfg.project_filenames)
            if path.exists()
        )
        policy_paths = tuple(self._root / name for name in context_cfg.policy_filenames)
        documents = MarkdownDocuments(
            self._root,
            storage.db,
            policy_paths=policy_paths,
            project_paths=project_books,
        )
        retriever = MemoryRetriever(
            storage.db,
            document_root=self._root,
            documents=documents,
            allowed_document_paths=(*policy_paths, *project_books),
            experience_config=experience_config, context_config=context_cfg,
            memory_jobs=storage.memory_jobs,
        )
        self._context = MemoryContextLoader(
            root=self._root,
            policy_paths=policy_paths,
            project_paths=project_books,
            document_registry=storage.documents,
            documents=documents,
            experience_retriever=retriever,
            config=context_cfg,
        )
        review = MemoryReviewConfig()
        maintenance = []
        if experience_config.enabled:
            from agent.core.provider import build_experience_judge
            from .memory_reflection import MemoryReflection
            from .memory_embedding import ArkEmbedding
            from .memory_embedding_worker import MemoryEmbeddingWorker

            judge = build_experience_judge(experience_config)
            embedding = ArkEmbedding.from_env(config=experience_config)
            if judge is not None and memory_model is not None:
                maintenance.append(
                    MemoryReflection(
                        storage,
                        judge,
                        experience_config,
                        review_config=review,
                    )
                )
            if embedding is not None:
                maintenance.append(
                    MemoryEmbeddingWorker(
                        storage,
                        embedding=embedding,
                        config=experience_config,
                    )
                )
        reviewer = MemoryBatchReviewer(extractor, validator=MemoryValidator())
        self._worker = MemoryReviewWorker(
            storage,
            reviewer,
            storage.review_committer,
            maintenance=maintenance,
            review_config=review,
        )
        from .edit import MemoryEditor
        from .tools import MemorySearchTool, MemoryReadTool, MemoryEditTool
        self._retriever = retriever
        self._documents = documents
        self._editor = MemoryEditor(storage.memory, documents)
        self._committer = MemoryTurnCommitter(jobs=storage.memory_jobs,
            scheduler=storage.review_scheduler, card_mutator=storage.card_mutations)
        self._tools = (MemorySearchTool(self), MemoryReadTool(self), MemoryEditTool(self))
        storage.sessions.attach_memory_committer(self)

    @staticmethod
    def model_key(model):
        return experience_model_key(model)

    def freeze(self, scope, *, session_id, query="", persist=True):
        return self._context.freeze(scope, session_id=session_id, query=query, persist=persist)

    def get_tools(self):
        return self._tools

    def search(self, scope, query, **options):
        return self._retriever.search(scope, query, **options)

    def read(self, scope, reference, **options):
        return self._retriever.read(scope, reference, **options)

    def edit(self, arguments, *, context):
        return self._editor.execute(arguments, context=context)

    def activity(self, scope, *, running):
        self._storage.review_scheduler.activity(scope.storage_key, running=running)

    def record_exposure(self, invocation, session, snapshot, perception_result, *,
                        iteration, after_seq, model_key):
        """成功请求才暂存曝光；自动经验和手动读卡共用唯一去重记录。"""
        scope = invocation.memory_scope
        if scope is None or session.session_id != invocation.session_id:
            return
        source = next((message for message in session.messages
            if message.message_id == invocation.source_message_id and message.role == "user"), None)
        if source is None:
            return
        exposures = source.memory_exposures
        def stage(card_id, revision, content):
            identity = (card_id, revision, model_key)
            if any((item["card_id"], item["card_revision"], item["model_key"]) == identity for item in exposures):
                return
            exposures.append(dict(card_id=card_id, card_revision=revision, model_key=model_key,
                card_content=content, context=dict(first_iteration=iteration, after_seq=after_seq)))
        included_experience = set(perception_result.included_experience_ids)
        current_experience_visible = any(message.message_id in included_experience
            and message.turn_id == invocation.turn_id for message in session.messages)
        if (snapshot is not None and snapshot.scope.storage_key == scope.storage_key
                and snapshot.session_id == session.session_id and current_experience_visible):
            for entry in snapshot.experience_entries:
                if entry.card_id and entry.revision:
                    stage(entry.card_id, entry.revision, entry.render())
        visible = {(message.get("tool_call_id"), message.get("content"))
                   for message in perception_result.messages if message.get("role") == "tool"
                   and isinstance(message.get("content"), str)}
        for call in session.tool_calls:
            if (call.turn_id != invocation.turn_id or not call.ok or call.tool_name != "memory_read"
                    or not call.readback_reference or not call.readback_reference.startswith("card:")):
                continue
            data = call.result_json or {}
            revision = data.get("card_revision")
            if (isinstance(revision, bool) or not isinstance(revision, int) or revision < 1
                    or data.get("reference") != call.readback_reference):
                continue
            text = call.text
            if text and (call.protocol_id, text) in visible:
                stage(call.readback_reference.partition(":")[2], revision, text)

    def apply_turn(self, conn, session, turn, *, scope, on_mutation=None):
        self._committer.apply_turn(conn, session, turn, scope=scope, on_mutation=on_mutation)

    def on_session_reset(self, conn, session, *, scope):
        self._committer.on_session_reset(conn, session, scope=scope)

    def after_commit(self, turn):
        self._worker.notify()

    def on_session_end(self, session):
        self._worker.notify()

    def start(self):
        self._worker.start()

    def stop(self, timeout=30):
        self._storage.review_scheduler.flush_all()
        self._worker.stop(timeout=timeout)
        self._worker.process_pending()
