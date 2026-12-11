from dataclasses import replace
from datetime import datetime, timedelta, timezone

from agent.types.memory.experience import MemoryExperienceConfig
from agent.core.memory.memory_embedding_worker import MemoryEmbeddingWorker
from agent.core.memory.memory_embedding import cached_embedding
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.types.memory.items import UserMemoryItem, content_sha256
from agent.types.memory.scope import IdentityScope
from agent.types.memory.items import CardSourceRefItem


SCOPE = IdentityScope(user_id="u")


def seed(storage, identities=("a", "b", "c"), *, scope=SCOPE):
    cards = []
    for index, identity in enumerate(identities):
        content = f"Read attempt {index}: retry succeeded; never retry writes."
        cards.append(storage.memory.put(UserMemoryItem(card_id=identity,kind="reusable_experience",scope_key=scope.storage_key,
            payload=dict(subject="fixture_project",applicability="safe reads",action="retry once",outcome="succeeded",limitations="never writes",outcome_status="success"),
            keywords=("HTTP","GET","retry"),source_refs=(CardSourceRefItem(source_type="message",source_id="message:"+identity),),
            used_count=6,judge_count=6,effective_count=6,helpful_count=6)))
    return cards


class Embedding:
    model = "embed-test"

    def __init__(self, storage, *, fail=False, hook=None):
        self.storage, self.fail, self.hook = storage, fail, hook
        self.calls = []

    def embed_batch(self, texts):
        assert not self.storage.db._write_lock._is_owned()
        self.calls.append(tuple(texts))
        if self.hook:
            self.hook()
        if self.fail:
            raise RuntimeError("offline")
        return tuple((1.0, 0.1) for _ in texts)


def maintenance(storage, *, embedding=None, config=None, **kwargs):
    return MemoryEmbeddingWorker(storage, embedding or Embedding(storage), config=config, **kwargs)


def test_embedding_only_updates_cache_and_preserves_cards_and_feedback(tmp_path):
    storage = RuntimeStorage.open(tmp_path / "cache.db")
    original = seed(storage)
    embedding = Embedding(storage)
    worker = maintenance(storage, embedding=embedding)
    assert worker.run_once(SCOPE).embedded == 3
    assert worker.run_once(SCOPE).embedded == 0
    assert len(embedding.calls) == 1
    for before in original:
        after = storage.memory.get(before.card_id)
        assert after.payload == before.payload
        assert (after.used_count, after.judge_count, after.effective_count,
                after.helpful_count, after.harmful_count) == (6, 6, 6, 6, 0)
        assert cached_embedding(after, embedding.model) is not None
    with storage.db.read() as conn:
        assert conn.execute("SELECT count(*) FROM memory_cards").fetchone()[0] == 3
        assert conn.execute("SELECT count(*) FROM memory_jobs").fetchone()[0] == 0


def test_embedding_batch_limit_bounds_external_work(tmp_path):
    storage = RuntimeStorage.open(tmp_path / "bounded.db")
    seed(storage, tuple(str(index) for index in range(10)))
    embedding = Embedding(storage)
    worker = maintenance(storage, embedding=embedding,
        config=replace(MemoryExperienceConfig(), embedding_batch_size=3))
    assert worker.run_once(SCOPE).embedded == 3
    assert len(embedding.calls) == 1 and len(embedding.calls[0]) == 3


def test_embedding_failures_have_bounded_backoff_without_another_table(tmp_path):
    storage = RuntimeStorage.open(tmp_path / "agent.db")
    seed(storage, ("a",))
    now = [1000.]
    embedding = Embedding(storage, fail=True)
    worker = maintenance(storage, embedding=embedding, clock=lambda: now[0])
    worker.run_once()
    worker.run_once()
    assert len(embedding.calls) == 1
    for _ in range(4):
        now[0] += 600
        worker.run_once()
    assert len(embedding.calls) == 3
    assert not storage.memory_jobs.list()


def test_changed_guidance_cannot_receive_a_vector_computed_for_old_guidance(tmp_path):
    storage = RuntimeStorage.open(tmp_path / "agent.db")
    seed(storage, ("a",))

    def change():
        card = storage.memory.get("a")
        storage.memory.put(card.model_copy(update={"payload":{**card.payload,"limitations":"never retry network calls"}}),
                           expected_revision=card.revision)

    result = maintenance(storage, embedding=Embedding(storage, hook=change)).run_once(SCOPE)
    assert result.embedded == 0
    assert cached_embedding(storage.memory.get("a"), "embed-test") is None


def test_embedding_reservation_prevents_a_second_worker_from_paying_for_the_same_card(tmp_path):
    storage = RuntimeStorage.open(tmp_path / "agent.db")
    seed(storage, ("a",))
    second_embedding = Embedding(storage)
    second = maintenance(storage, embedding=second_embedding)
    first = maintenance(storage, embedding=Embedding(storage, hook=lambda: second.run_once(SCOPE)))
    assert first.run_once(SCOPE).embedded == 1
    assert not second_embedding.calls


def test_embedding_backlog_progresses_past_the_scan_window(tmp_path):
    storage = RuntimeStorage.open(tmp_path / "agent.db")
    seed(storage, tuple(str(index) for index in range(7)))
    embedding = Embedding(storage)
    config = replace(MemoryExperienceConfig(), embedding_batch_size=3)
    worker = MemoryEmbeddingWorker(storage, embedding=embedding, config=config)
    assert [worker.run_once(SCOPE).embedded for _ in range(3)] == [3, 3, 1]
    assert all(cached_embedding(storage.memory.get(str(index)), "embed-test") is not None
               for index in range(7))


