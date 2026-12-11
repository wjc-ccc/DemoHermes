"""最小协议的数据库、队列与真实来源闭环验收。"""
import sqlite3
import pytest
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.types.memory.scope import IdentityScope
from agent.types.memory.review_scheduler import MemoryScheduleConfig
from agent.types.memory.experience import MemoryExperienceConfig
from agent.core.storage.sqlite.memory_retrieval import MemoryRetriever
from tests.memory.minimal_fixtures import turn, card, reflection

CARD_COLUMNS = {
    "card_id",
    "scope_key",
    "kind",
    "slot_key",
    "payload_json",
    "keywords_json",
    "source_refs_json",
    "status",
    "revision",
    "updated_at",
    "used_count",
    "judge_count",
    "effective_count",
    "helpful_count",
    "harmful_count",
    "embedding_json",
}
JOB_COLUMNS = {
    "job_id",
    "scope_key",
    "job_type",
    "status",
    "input_json",
    "result_json",
    "attempt_count",
    "available_at",
    "claim_token",
    "lease_expires_at",
    "created_at",
    "completed_at",
    "last_error",
}


def test_exact_minimal_schema_and_no_legacy_tables(tmp_path):
    storage = RuntimeStorage.open(tmp_path / "agent.db")
    with storage.db.read() as conn:
        assert {
            r[1] for r in conn.execute("PRAGMA table_info(memory_cards)")
        } == CARD_COLUMNS
        assert {
            r[1] for r in conn.execute("PRAGMA table_info(memory_jobs)")
        } == JOB_COLUMNS
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert not tables.intersection(
            {
                "jobs",
                "memory_experiences",
                "memory_terms",
                "memory_evidence",
                "memory_card_versions",
                "memory_conflicts",
                "memory_review_turns",
                "memory_card_decisions",
            }
        )
        assert "memory_pending" in {
            r[1] for r in conn.execute("PRAGMA table_info(turns)")
        }


@pytest.fixture
def storage(tmp_path):
    return RuntimeStorage.open(tmp_path / "agent.db")


@pytest.fixture
def scope():
    return IdentityScope(user_id="alice")


def test_twenty_turns_four_jobs_no_token_trigger(storage, scope):
    records = [
        turn(
            storage,
            scope,
            text="极长来源" * 20000 if n == 0 else f"正常轮次{n}",
            finished=1000 + n,
        )[0]
        for n in range(20)
    ]
    jobs = storage.memory_jobs.list(job_type="extract")
    assert len(jobs) == 4 and all(len(j.input["turn_ids"]) == 5 for j in jobs)
    assert sorted(t for j in jobs for t in j.input["turn_ids"]) == sorted(
        r.turn_id for r in records
    )
    assert storage.review_scheduler.flush_all() == 0


def test_idle_boundary_restart_and_concurrent_flush(storage, scope):
    from concurrent.futures import ThreadPoolExecutor

    for n in range(3):
        turn(storage, scope, finished=1_000_000)
    assert not storage.memory_jobs.list()
    assert storage.review_scheduler.flush_due(now=1059000) == 0
    restarted = RuntimeStorage.open(storage.db.path)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(
                lambda _: restarted.review_scheduler.flush_due(now=1060000), range(4)
            )
        )
    assert sum(results) == 1
    assert len(restarted.memory_jobs.list()) == 1
    for n in range(4):
        turn(restarted, scope, finished=1_100_000)
    assert len(restarted.memory_jobs.list()) == 1
    turn(restarted, scope, finished=1_100_000)
    assert len(restarted.memory_jobs.list()) == 2


def test_failed_turns_not_pending_reset_and_shutdown_flush(storage, scope):
    record, session = turn(storage, scope, completed=False)
    with storage.db.read() as conn:
        assert (
            conn.execute(
                "SELECT memory_pending FROM turns WHERE turn_id=?", (record.turn_id,)
            ).fetchone()[0]
            == 0
        )
    record, session = turn(storage, scope)
    storage.sessions.close_and_reset(session.session_key, session, scope=scope)
    assert len(storage.memory_jobs.list()) == 1
    turn(storage, scope)
    assert storage.review_scheduler.flush_all() == 1
    assert storage.review_scheduler.flush_all() == 0


@pytest.mark.parametrize("query", ["Atlas pytest", "Atlas虚拟环境", "Atlas项目Windows"])
def test_bm25_scope_project_boundary_and_complete_limits(storage, scope, query):
    item = card(storage, scope)
    other = card(storage, scope, subject="Atlas2")
    foreign = card(storage, IdentityScope(user_id="bob"))
    retriever = MemoryRetriever(storage.db)
    hits = retriever.recall(scope, query)
    assert [h.card_id for h in hits] == [item.card_id]
    assert "不修改全局Python依赖" in hits[0].content
    assert retriever.recall(scope, "不存在的斑马业务QXYZ987") == ()
    assert retriever.search(scope, "card:" + foreign.card_id) == ()
    assert retriever.search(scope, "card:" + item.card_id)[0].revision == 1
    assert [h.card_id for h in retriever.recall(scope, "Atlas2 pytest")] == [
        other.card_id
    ]


def test_path_and_disabled_manual_search(storage, scope):
    item = card(storage, scope, words=("D:/Atlas/.venv/python.exe",))
    retriever = MemoryRetriever(storage.db)
    assert retriever.recall(scope, "D:/Atlas/.venv/python.exe")
    storage.memory.put(
        item.model_copy(update={"status": "disabled"}), expected_revision=1
    )
    assert not retriever.recall(scope, "pytest")
    assert retriever.search(scope, "pytest", source="card")
    assert retriever.read(scope, "card:" + item.card_id)


def test_positive_negative_unknown_and_unused_are_independent_events(storage, scope):
    positive = card(storage, scope)
    harmful = card(storage, scope)
    unknown = card(storage, scope)
    unused = card(storage, scope)
    storage.memory_jobs.activate_model("test:model")
    retriever = MemoryRetriever(storage.db, memory_jobs=storage.memory_jobs)
    for n in range(5):
        reflection(storage, scope, positive)
        reflection(storage, scope, harmful, effect="harmful")
        reflection(storage, scope, unknown, adopted="unknown", effect="unknown")
        reflection(storage, scope, unused, adopted="no", effect="unknown")
    assert storage.memory.get(harmful.card_id).status.value == "disabled"
    assert storage.memory.get(unknown.card_id).status.value == "active"
    explain = retriever.explain_recall(scope, "Atlas pytest")
    by_id = {c["card_id"]: c for c in explain["candidates"]}
    assert by_id[positive.card_id]["maturity"] == 5 / 8
    assert by_id[positive.card_id]["score"] > by_id[unknown.card_id]["score"]
    assert by_id[unused.card_id]["unused_multiplier"] == 0.75
    assert by_id[harmful.card_id]["exclusion_reason"] == "recall_disabled"


def test_exposure_duplicate_rejudge_body_revision_and_model_switch(storage, scope):
    item = card(storage, scope)
    job, result = reflection(storage, scope, item)
    storage.memory_jobs.complete_reflection(job, result)
    with storage.db.write() as conn:
        assert (
            storage.memory_jobs.record_exposure(
                conn,
                scope=scope,
                card_id=item.card_id,
                card_revision=1,
                turn_id=job.input["turn_id"],
                model_key="test:model",
                visible_content=job.input["visible_content"],
                first_iteration=1,
                after_seq=job.input["after_seq"],
            )
            == job.job_id
        )
    assert storage.memory.get(item.card_id).helpful_count == 1
    storage.memory_jobs.rejudge(job.job_id, {**result, "effect": "harmful"})
    current = storage.memory.get(item.card_id)
    assert (current.used_count, current.helpful_count, current.harmful_count) == (
        1,
        0,
        1,
    )
    storage.memory_jobs.activate_model("different:model")
    assert storage.memory.get(item.card_id).used_count == 0
    storage.memory_jobs.activate_model("test:model")
    assert storage.memory.get(item.card_id).harmful_count == 1
    current = storage.memory.get(item.card_id)
    updated = storage.memory.put(
        current.model_copy(
            update={"payload": {**current.payload, "limitations": "只限Atlas，先备份。"}}
        ),
        expected_revision=1,
    )
    assert (
        updated.revision == 2 and updated.used_count == 0 and updated.embedding is None
    )
    storage.memory_jobs.rejudge(job.job_id, result)
    assert storage.memory.get(item.card_id).used_count == 0
    updated = storage.memory.put(
        updated.model_copy(update={"keywords": ("pytest",)}), expected_revision=2
    )
    assert updated.revision == 2


def test_lease_fencing_and_finite_retries(storage, scope):
    from agent.core.storage.sqlite.memory_jobs import enqueue_memory_job
    from agent.core.storage.sqlite.errors import LeaseLostError

    with storage.db.write() as conn:
        enqueue_memory_job(
            conn,
            scope_key=scope.storage_key,
            job_type="extract",
            input={"turn_ids": []},
            identity="test",
            now=0,
        )
    stale = storage.memory_jobs.claim(job_type="extract", now=0, lease_ms=100)
    current = storage.memory_jobs.claim(job_type="extract", now=100, lease_ms=100)
    with pytest.raises(LeaseLostError):
        storage.memory_jobs.complete(stale, {}, now=101)
    assert current.attempt_count == 2
    storage.memory_jobs.claim(job_type="extract", now=200, lease_ms=100)
    assert storage.memory_jobs.claim(job_type="extract", now=300) is None
    assert storage.memory_jobs.get("test").status == "failed"


def test_reflection_waits_for_idle_and_never_attributes_before_exposure(storage, scope):
    from agent.core.memory.memory_reflection import MemoryReflection
    from agent.types.memory.feedback import MemoryUsageResultItem

    item = card(storage, scope)
    import time

    base = time.time()
    record, session = turn(storage, scope, finished=int(base * 1000), tool=True, exposure=item)
    calls = []

    class Judge:
        def judge_usage(self, requests):
            calls.extend(requests)
            return [
                MemoryUsageResultItem(
                    r.job_id,
                    "yes",
                    "helpful",
                    "有测试结果",
                    tuple(e["reference"] for e in r.evidence),
                )
                for r in requests
            ]

    worker = MemoryReflection(
        storage, Judge(), MemoryExperienceConfig(), clock=lambda: base + 179
    )
    assert not worker.run_once()
    worker._clock = lambda: base + 180
    storage.review_scheduler.activity(
        scope.storage_key, running=True, now=int(base * 1000)
    )
    assert not worker.run_once()
    storage.review_scheduler.activity(
        scope.storage_key, running=False, now=int(base * 1000)
    )
    assert worker.run_once()
    assert calls and storage.memory.get(item.card_id).helpful_count == 1
    job = storage.memory_jobs.list(job_type="reflection")[0]
    assert set(job.input) == {
        "trigger",
        "card_id",
        "card_revision",
        "turn_id",
        "model_key",
        "visible_content",
        "first_iteration",
        "after_seq",
    }
    from dataclasses import replace

    later = replace(
        job,
        input={
            **job.input,
            "after_seq": session.messages[-1].seq_id,
            "first_iteration": 3,
        },
    )
    request = worker._request(later)
    assert not request.evidence and request.before_evidence


def test_model_protocol_and_tools_have_no_deleted_fields(storage):
    from agent.types.memory.items import UserMemoryItem
    from agent.types.memory.extraction import MemoryCardDraftItem, MemoryProposal
    from agent.core.memory.edit import MemoryEditor

    removed = {
        "title",
        "summary",
        "confidence",
        "priority",
        "metadata",
        "evidence_quotes",
        "layer",
        "scope",
        "source_ref",
        "source_type",
        "content_hash",
        "token_count",
        "recall_enabled",
        "created_at",
        "valid_from",
        "valid_until",
    }
    for cls in (UserMemoryItem, MemoryCardDraftItem, MemoryProposal):
        assert not removed.intersection(cls.model_fields)
    assert not {"title", "summary", "confidence"}.intersection(
        MemoryEditor.parameters["properties"]
    )


def test_extraction_one_call_per_batch_program_refs_and_correction(storage, scope):
    from agent.core.memory.memory_extractor import MemoryExtractor
    from agent.core.memory.memory_batch_reviewer import MemoryBatchReviewer
    from agent.core.memory.memory_review_worker import MemoryReviewWorker
    from agent.types.model import ModelResponse
    from tests.prompt_fakes import decode_memory_input, memory_output

    requests = []

    class Model:
        name, model_name = "fake", "extract"

        def chat(self, messages, **kwargs):
            requests.append(messages)
            view = decode_memory_input(messages[-1]["content"])
            correction = "更正" in view["sources"][0]["user_text"]
            draft = dict(
                kind="ongoing_fact",
                subject="Atlas",
                attribute="截止时间",
                content="Atlas截止时间为周四18:00。" if correction else "Atlas截止时间为周三18:00。",
                source_turn_refs=[view["sources"][0]["turn_id"]],
                keywords=["Atlas", "截止时间"],
            )
            if correction:
                draft["update_card_ref"] = view["existing_cards"][0]["card_ref"]
            return ModelResponse(
                text=memory_output([draft]),
                usage={"prompt_tokens": 20, "completion_tokens": 10},
            )

    reviewer = MemoryBatchReviewer(MemoryExtractor(Model(), storage.memory))
    worker = MemoryReviewWorker(storage, reviewer, storage.review_committer)
    for _ in range(5):
        turn(storage, scope, "Atlas截止时间为周三18:00。")
    assert worker.process_pending() == 1
    original = storage.memory.search(scope)[0]
    assert original.payload["content"] == "Atlas截止时间为周三18:00。"
    assert original.source_refs
    source_id = original.source_refs[0].source_id
    assert MemoryRetriever(storage.db).read(scope, "message:" + source_id)
    for _ in range(5):
        turn(storage, scope, "明确更正Atlas截止时间，改为周四18:00。")
    assert worker.process_pending() == 1
    current = storage.memory.search(scope)[0]
    assert "周四" in current.payload["content"]
    assert storage.memory.get(original.card_id).status.value == "superseded"
    assert current.used_count == 0 and len(requests) == 2
    jobs = storage.memory_jobs.list(job_type="extract")
    assert all(j.status == "completed" and storage.memory_traces.list(job_id=j.job_id) for j in jobs)
    assert all(
        set(j.result) == {"card_ids", "replaced", "rejected", "skipped"}
        for j in jobs
    )


def test_local_validation_rejects_bad_number_and_sensitive_value(storage, scope):
    from agent.core.memory.memory_extractor import MemoryExtractor
    from agent.core.memory.memory_batch_reviewer import MemoryBatchReviewer
    from agent.types.model import ModelResponse
    from tests.prompt_fakes import memory_output

    record, session = turn(storage, scope, "Atlas任务测试通过12个，使用项目虚拟环境，未验证其他机器。")

    class Model:
        def chat(self, messages, **kwargs):
            return ModelResponse(
                text=memory_output(
                    [
                        dict(
                            kind="reusable_experience",
                            subject="Atlas",
                            source_turn_refs=["T1"],
                            applicability="Atlas项目测试",
                            action="使用项目虚拟环境",
                            outcome="通过99个",
                            limitations="未验证其他机器",
                            outcome_status="success",
                            keywords=["pytest"],
                        )
                    ]
                )
            )

    result = MemoryBatchReviewer(MemoryExtractor(Model(), storage.memory)).review_batch(
        (record,), (session,)
    )
    assert not tuple(candidate.user_item for candidate in result.candidates if candidate.accepted)
    assert any(
        "unsupported" in code
        for entry in result.candidates
        for code in entry.validation_codes
    )


def test_embedding_is_cached_without_extra_jobs(storage, scope):
    from agent.core.memory.memory_embedding_worker import MemoryEmbeddingWorker

    item = card(storage, scope)

    class Embedding:
        model = "test-vector"
        calls = 0

        def embed_batch(self, texts):
            self.calls += 1
            return [[1.0, 0.0] for text in texts]

    embed = Embedding()
    worker = MemoryEmbeddingWorker(storage, embedding=embed)
    first = worker.run_once()
    worker.run_once()
    assert embed.calls == 1
    saved = storage.memory.get(item.card_id)
    assert saved.embedding == {"model": "test-vector", "vector": [1.0, 0.0]}
    assert saved.revision == 1 and not storage.memory_jobs.list()
