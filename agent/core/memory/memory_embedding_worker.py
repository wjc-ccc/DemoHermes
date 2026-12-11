"""向量是可选缓存；失败不重跑提取，也不增加第三类持久化任务。"""
from dataclasses import dataclass
import threading
import time
from agent.core.storage.sqlite.memory_store import (
    query_user_memories,
    read_user_memory,
    put_user_memory,
)
from .memory_embedding import (
    cached_embedding,
    experience_embedding_text,
    validate_vector,
)
from agent.types.memory.experience import MemoryExperienceConfig
from agent.types.memory.trace import MemoryRun, MemoryStep, now_ms
from agent.core.storage.sqlite.memory_trace_store import put_run
from .memory_trace import MemoryRecorder

_LOCK = threading.Lock()
_INFLIGHT = set()


@dataclass(frozen=True)
class EmbeddingResultItem:
    embedded: int = 0
    errors: int = 0
    skipped: int = 0


class MemoryEmbeddingWorker:
    def __init__(self, storage, embedding=None, config=None, *, clock=time.time):
        self.storage, self.embedding, self.config = (
            storage,
            embedding,
            config or MemoryExperienceConfig(),
        )
        self.clock = clock
        self._failures = {}

    def run_once(self, scope=None):
        if self.embedding is None or not self.config.enabled:
            return EmbeddingResultItem(skipped=1)
        where = "kind='reusable_experience' AND status='active'"
        args = []
        if scope is not None:
            where += " AND scope_key=?"
            args.append(scope.storage_key)
        with self.storage.db.read() as conn:
            cards = query_user_memories(
                conn, where + " ORDER BY embedding_json IS NOT NULL,card_id", tuple(args)
            )
        batch = []
        keys = []
        for card in cards:
            key = (
                str(self.storage.db.path),
                card.card_id,
                card.revision,
                self.embedding.model,
            )
            count, due = self._failures.get(key, (0, 0))
            if (
                cached_embedding(card, self.embedding.model) is not None
                or count >= self.config.embedding_max_attempts
                or self.clock() < due
            ):
                continue
            text = experience_embedding_text(card)
            with _LOCK:
                if key in _INFLIGHT:
                    continue
                _INFLIGHT.add(key)
            batch.append((card, text))
            keys.append(key)
            if len(batch) >= self.config.embedding_batch_size:
                break
        if not batch:
            return EmbeddingResultItem()
        attribution = {}
        with self.storage.db.read() as conn:
            for card, text in batch:
                turns = []
                for ref in card.source_refs:
                    if ref.source_type not in ("message", "tool_call"):
                        continue
                    table, column = ("messages", "message_id") if ref.source_type == "message" else ("tool_calls", "tool_call_id")
                    row = conn.execute("SELECT x.turn_id FROM " + table + " x JOIN sessions s USING(session_id) WHERE x."
                        + column + "=? AND s.scope_key=?", (ref.source_id, card.scope_key)).fetchone()
                    if row and row[0]:
                        turns.append(row[0])
                attribution[card.card_id] = tuple(dict.fromkeys(turns))
        turn_ids = tuple(dict.fromkeys(t for turns in attribution.values() for t in turns))
        references = ["card:" + card.card_id for card, _ in batch]
        recorder = MemoryRecorder(MemoryRun(scope_key=batch[0][0].scope_key, name="embedding.request",
            inputs=dict(shared_call=True, source_refs=references)),
            on_change=lambda run: self.storage.memory_traces.put(run, turn_ids=turn_ids, source_refs=references))
        self.storage.memory_traces.put(recorder.snapshot(), turn_ids=turn_ids, source_refs=references)
        def cache_evidence(conn, results, status, error=None):
            for scope_key in dict.fromkeys(card.scope_key for card, _ in batch):
                selected = [(card, text) for card, text in batch if card.scope_key == scope_key]
                run = MemoryRun(scope_key=scope_key, name="embedding.cache", started_at=recorder.run.started_at,
                    finished_at=now_ms(), status=status, error=error,
                    inputs=dict(cards=[dict(source_ref="card:" + card.card_id, source_version=str(card.revision), content=text)
                        for card, text in selected], call_run_id=recorder.run.run_id),
                    outputs=dict(results=[r for r in results if r["card_id"] in {card.card_id for card,_ in selected}]))
                put_run(conn, run, turn_ids=tuple(t for card,_ in selected for t in attribution[card.card_id]),
                    source_refs=tuple("card:" + card.card_id for card,_ in selected))
        stored = 0
        try:
            with recorder.activate():
                vectors = self.embedding.embed_batch([text for _, text in batch])
            if len(vectors) != len(batch):
                raise ValueError("向量批次大小不一致")
            dimensions = getattr(self.embedding, "dimensions", None)
            checked = []
            for vector in vectors:
                checked.append(validate_vector(vector, dimensions=dimensions))
                dimensions = len(checked[-1])
            with self.storage.db.write() as conn:
                results = []
                for (old, _), vector in zip(batch, checked):
                    current = read_user_memory(
                        conn, old.card_id, scope_key=old.scope_key
                    )
                    if (
                        current is None
                        or current.revision != old.revision
                        or current.payload != old.payload
                        or current.status.value != "active"
                    ):
                        results.append(dict(card_id=old.card_id, status="ignored", reason="card_version_or_status_changed", dimensions=len(vector)))
                        continue
                    put_user_memory(
                        conn,
                        current.model_copy(
                            update={
                                "embedding": {
                                    "model": self.embedding.model,
                                    "vector": list(vector),
                                }
                            }
                        ),
                        expected_revision=current.revision,
                    )
                    stored += 1
                    results.append(dict(card_id=old.card_id, status="updated", dimensions=len(vector)))
                cache_evidence(conn, results, "succeeded")
            self.storage.memory_traces.put(recorder.finish(status="succeeded"), turn_ids=turn_ids, source_refs=references)
            return EmbeddingResultItem(embedded=stored)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            self.storage.memory_traces.put(recorder.finish(status="failed", error=error), turn_ids=turn_ids, source_refs=references)
            with self.storage.db.write() as conn:
                cache_evidence(conn, [], "failed", error)
            for key in keys:
                count = self._failures.get(key, (0, 0))[0] + 1
                self._failures[key] = (count, self.clock() + self.config.embedding_backoff_seconds * self.config.embedding_backoff_multiplier ** (count - 1))
            return EmbeddingResultItem(errors=1)
        finally:
            with _LOCK:
                _INFLIGHT.difference_update(keys)
