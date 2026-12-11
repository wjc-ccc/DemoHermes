from __future__ import annotations

from agent.core.memory.memory_extractor import MemoryExtractor
from agent.types.memory.review_scheduler import MemoryScheduleConfig
from agent.types.memory.scope import IdentityScope
from agent.core.memory.memory_batch_reviewer import MemoryBatchReviewer
from agent.core.memory.memory_review_worker import MemoryReviewWorker
from agent.types.memory.source import TurnRecord
from agent.types.conversation import Message
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage


def _commit(storage, scope):
    session = storage.sessions.get_or_create("slot", scope=scope)
    user = session.add_message(Message(message_id="m1", role="user",
                                       content_text="你好，今天见面。"))
    storage.sessions.commit_turn(session, TurnRecord(
        turn_id="t1", session_id=session.session_id,
        user_message_id=user.message_id,
        started_at=1, finished_at=2, status="completed",
    ), scope=scope)


def _worker(storage, model):
    extractor = MemoryExtractor(model, storage.memory)
    return MemoryReviewWorker(
        storage, MemoryBatchReviewer(extractor),
        storage.review_committer,
        review_config=__import__("agent.types.memory.review_worker",fromlist=["MemoryReviewConfig"]).MemoryReviewConfig(max_attempts=2),
    )


def test_empty_batch_completes_without_card(tmp_path):
    class Empty:
        def chat(self, messages):
            return {"text": '{"cards":[],"skipped":[]}'}

    storage = RuntimeStorage.open(tmp_path / "agent.db",
                                  memory_schedule_config=MemoryScheduleConfig(batch_turns=1))
    scope = IdentityScope(tenant_id="cli", user_id="u1")
    _commit(storage, scope)
    assert _worker(storage, Empty()).process_pending() == 1
    assert storage.memory_jobs.list(job_type="extract")[0].status == "completed"
    assert storage.memory.search(scope, "") == ()


def test_model_error_is_retryable_failure_not_empty_success(tmp_path):
    class Broken:
        def chat(self, messages):
            raise RuntimeError("unavailable")

    storage = RuntimeStorage.open(tmp_path / "agent.db",
                                  memory_schedule_config=MemoryScheduleConfig(batch_turns=1))
    scope = IdentityScope(tenant_id="cli", user_id="u1")
    _commit(storage, scope)
    assert _worker(storage, Broken()).process_pending() == 1
    job = storage.memory_jobs.list(job_type="extract")[0]
    assert job.status == "pending"
    assert storage.memory.search(scope, "") == ()


def test_worker_poll_flushes_idle_sources_without_a_separate_timer(tmp_path, monkeypatch):
    from agent.core.storage.sqlite import memory_review_scheduler as scheduler_module
    base = scheduler_module.milliseconds()
    monkeypatch.setattr(scheduler_module, "milliseconds", lambda: base)

    class Empty:
        def chat(self, messages):
            return {"text": '{"cards":[],"skipped":[]}'}

    storage = RuntimeStorage.open(tmp_path / "idle.db")
    scope = IdentityScope(user_id="idle")
    _commit(storage, scope)
    with storage.db.write() as conn:
        conn.execute("UPDATE turns SET finished_at=?",(base,))
    clock = [(base + 59_000) / 1000]
    extractor = MemoryExtractor(Empty(), storage.memory)
    worker = MemoryReviewWorker(storage, MemoryBatchReviewer(extractor), storage.review_committer, clock=lambda: clock[0])
    assert worker.process_pending() == 0
    clock[0] = (base + 60_000) / 1000
    assert worker.process_pending() == 1
    assert storage.memory_jobs.list(job_type="extract")[0].status == "completed"
    assert worker.process_pending() == 0

