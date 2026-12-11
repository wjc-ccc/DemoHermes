from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import json
from types import SimpleNamespace

import pytest

from agent.types.memory.extractor import MemoryExtractionConfig
from agent.types.memory.experience import experience_model_key
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.types.memory.feedback import MemoryUsageResultItem
from agent.types.memory.items import UserMemoryItem, content_sha256
from agent.types.memory.scope import IdentityScope
from agent.types.memory.items import CardSourceRefItem,make_slot_key
from agent.types.memory.categories import UserCardKind
from agent.types.model import ModelResponse
from scripts.golden_memory_runtime import (
    CARD_ONLY_SYSTEM, answer_once, bootstrap_checkpoint, cards_snapshot,
    drain_feedback, import_prefix, rank_case_cards,
)
from tests.prompt_fakes import decode_memory_input


def _rows():
    def row(seq, role, content, **kwargs):
        return {"seq": seq, "message_id": f"m-{seq}", "role": role,
                "content": content, "turn_id": "raw-group-with-different-semantics",
                "created_at": f"2026-10-15T00:00:{seq:02d}+00:00", **kwargs}
    return [
        row(0, "user", "pytest 项目应使用虚拟环境。"),
        row(1, "assistant", "检查当前环境", tool_calls=[{"id": "tc-1", "name": "bash", "arguments": {"command": "pytest"}}]),
        row(2, "tool", "pytest: missing dependency", tool_call_id="tc-1", is_error=True),
        row(3, "assistant", "第一次环境检查结束。"),
        row(4, "assistant", "检查虚拟环境", tool_calls=[{"id": "tc-2", "name": "bash", "arguments": {"command": ".venv/python -m pytest"}}]),
        row(5, "tool", "pytest: 12 passed", tool_call_id="tc-2"),
        row(6, "assistant", "这次使用虚拟环境后测试通过。"),
        row(7, "user", "后续请求中继续使用中文。"),
        row(8, "assistant", "已记录本次请求。"),
    ]


class _ExtractModel:
    name = "offline-extractor"
    model_name = "fake"

    def __init__(self, *, fail=False):
        self.calls = []
        self.fail = fail

    def chat(self, messages, **kwargs):
        self.calls.append(messages)
        if self.fail:
            raise RuntimeError("offline extraction failure")
        return SimpleNamespace(text='{"cards":[],"skipped":[]}', usage={"input_tokens": 10, "output_tokens": 3})


def _store(tmp_path):
    return RuntimeStorage.open(tmp_path / "runtime.db"), IdentityScope(user_id="golden-memory-user")


def _add_card(storage, scope, identity, *, kind="reusable_experience", content=None, quote=None):
    content = content or f"pytest 项目卡片 {identity}：使用虚拟环境并核对依赖。"
    payload=dict(applicability="pytest项目缺少依赖时",action="使用项目虚拟环境",outcome="一次测试通过",limitations="仅本项目的一次观察",outcome_status="success") if kind=="reusable_experience" else dict(subject="user",attribute=identity,content=content)
    card=UserMemoryItem(card_id=identity,kind=kind,scope_key=scope.storage_key,payload=payload,
        slot_key=None if kind=="reusable_experience" else make_slot_key(UserCardKind(kind),"user",identity),keywords=("pytest","虚拟环境","依赖"),
        source_refs=(CardSourceRefItem(source_type="message",source_id="original-user"),) if quote else ())
    storage.memory.put(card)
    return card


def test_experiment_ranking_applies_maturity_and_excludes_disabled_cards(tmp_path):
    storage,scope=_store(tmp_path)
    for identity in ("good","new","bad","disabled"):
        _add_card(storage,scope,identity)
    with storage.db.write() as conn:
        conn.execute("UPDATE memory_cards SET used_count=5,judge_count=5,effective_count=5,helpful_count=5 WHERE card_id='good'")
        conn.execute("UPDATE memory_cards SET used_count=5,judge_count=5,effective_count=5,harmful_count=5 WHERE card_id='bad'")
        conn.execute("UPDATE memory_cards SET status='disabled' WHERE card_id='disabled'")
    ranked=rank_case_cards(storage,scope,"pytest 虚拟环境 依赖",int(datetime.now(timezone.utc).timestamp()*1000))
    assert [item.card_id for item in ranked]==["good","new","bad"]
    assert ranked[0].score>ranked[1].score>ranked[2].score


def test_import_keeps_source_ids_timestamps_errors_and_checkpoint_boundaries(tmp_path):
    storage, scope = _store(tmp_path)
    first = import_prefix(storage, scope, _rows(), raw_hash="raw-long", end_seq=3, checkpoint_id="cp1")
    assert first.imported_message_ids == ("m-0", "m-1", "m-2", "m-3")
    assert first.imported_tool_ids == ("tc-1",)
    session = storage.sessions.get_session(first.session_id)
    assert len(session.messages) == 4 and len(session.tool_calls) == 1
    assert session.messages[0].created_at == int(datetime(2026, 10, 15, tzinfo=timezone.utc).timestamp() * 1000)
    assert session.messages[2].tool_call_id == "tc-1"
    assert session.tool_calls[0].status == "error" and session.tool_calls[0].text == "pytest: missing dependency"
    assert session.tool_calls[0].created_at < session.tool_calls[0].finished_at
    second = import_prefix(storage, scope, _rows(), raw_hash="raw-long", end_seq=6, checkpoint_id="cp2")
    assert second.session_id == first.session_id
    assert second.imported_message_ids == ("m-4", "m-5", "m-6")
    assert second.imported_tool_ids == ("tc-2",)
    continuation = storage.executions.get_record(second.turn_ids[0])
    assert continuation.user_message_id == "m-0"
    session = storage.sessions.get_session(first.session_id)
    assert len(session.messages) == 7
    assert sum(m.role == "user" for m in session.messages) == 1
    again = import_prefix(storage, scope, _rows(), raw_hash="raw-long", end_seq=6, checkpoint_id="cp2")
    assert not again.turn_ids and not again.imported_message_ids
    with pytest.raises(ValueError, match="回退检查点"):
        import_prefix(storage, scope, _rows(), raw_hash="raw-long", end_seq=3, checkpoint_id="cp1")


def test_source_group_with_multiple_users_is_split_into_distinct_replay_segments(tmp_path):
    storage, scope = _store(tmp_path)
    imported = import_prefix(storage, scope, _rows(), raw_hash="raw", end_seq=8, checkpoint_id="cp3")
    assert len(imported.turn_ids) == 2
    records = [storage.executions.get_record(identity) for identity in imported.turn_ids]
    assert [r.user_message_id for r in records] == ["m-0", "m-7"]
    assert len(storage.sessions.get_session(imported.session_id).messages) == 9


def test_import_refuses_unclosed_tool_checkpoint_or_changed_history(tmp_path):
    storage, scope = _store(tmp_path)
    with pytest.raises(ValueError, match="完整助手回答"):
        import_prefix(storage, scope, _rows(), raw_hash="raw", end_seq=2, checkpoint_id="partial")
    import_prefix(storage, scope, _rows(), raw_hash="raw", end_seq=3, checkpoint_id="cp1")
    changed = _rows()
    changed[0]["content"] = "source changed"
    with pytest.raises(ValueError, match="发生变化"):
        import_prefix(storage, scope, changed, raw_hash="raw", end_seq=6, checkpoint_id="cp2")


def test_bootstrap_uses_real_review_and_commit_once_per_new_prefix(tmp_path):
    storage, scope = _store(tmp_path)
    model = _ExtractModel()
    config = MemoryExtractionConfig()
    first = bootstrap_checkpoint(storage, scope, _rows(), raw_hash="raw", end_seq=3,
        checkpoint_id="cp1", model=model, extraction_config=config)
    assert first.ok and first.processed_jobs == 1 and len(model.calls) == 1
    assert len([r for r in storage.memory_traces.list() if r.name=='memory.extract']) == 1
    first_sources = decode_memory_input(model.calls[0][-1]["content"])["sources"]
    assert {tool["tool_call_id"] for s in first_sources for tool in s["tools"]} == {"T1.tool1"}
    assert first_sources[0]["tools"][0]["result"] == "pytest: missing dependency"
    second = bootstrap_checkpoint(storage, scope, _rows(), raw_hash="raw", end_seq=6,
        checkpoint_id="cp2", model=model, extraction_config=config)
    assert second.ok and second.processed_jobs == 1 and len(model.calls) == 2
    second_sources = decode_memory_input(model.calls[1][-1]["content"])["sources"]
    assert {tool["tool_call_id"] for s in second_sources for tool in s["tools"]} == {"T1.tool1"}
    assert second_sources[0]["tools"][0]["result"] == "pytest: 12 passed"
    again = bootstrap_checkpoint(storage, scope, _rows(), raw_hash="raw", end_seq=6,
        checkpoint_id="cp2", model=model, extraction_config=config)
    assert again.ok and again.processed_jobs == 0 and len(model.calls) == 2


def test_bootstrap_surfaces_failed_job_without_automatic_paid_retry(tmp_path):
    storage, scope = _store(tmp_path)
    model = _ExtractModel(fail=True)
    result = bootstrap_checkpoint(storage, scope, _rows(), raw_hash="raw", end_seq=3,
        checkpoint_id="cp1", model=model, extraction_config=MemoryExtractionConfig())
    assert not result.ok and result.failed_jobs[0]["status"] == "failed"
    assert result.failed_jobs[0]["attempt_count"] == 1 and len(model.calls) == 1
    again = bootstrap_checkpoint(storage, scope, _rows(), raw_hash="raw", end_seq=3,
        checkpoint_id="cp1", model=model, extraction_config=MemoryExtractionConfig())
    assert not again.ok and again.processed_jobs == 0 and len(model.calls) == 1


def test_rank_covers_four_types_and_does_not_fill_with_irrelevant_or_expired_cards(tmp_path):
    storage, scope = _store(tmp_path)
    for number, kind in enumerate(("profile", "stable_preference", "ongoing_fact", "reusable_experience")):
        _add_card(storage, scope, f"c{number}", kind=kind)
    irrelevant = _add_card(storage, scope, "irrelevant", kind="ongoing_fact", content="晚餐采用寿司。")
    storage.memory.put(irrelevant.model_copy(update={"title": "晚餐", "summary": "寿司", "keywords": (), "revision": 2}), expected_revision=1)
    expired = _add_card(storage, scope, "expired", kind="ongoing_fact")
    storage.memory.put(expired.model_copy(update={"status":"superseded"}), expected_revision=1)
    ranked = rank_case_cards(storage, scope, "pytest 怎么运行", int(datetime.now(timezone.utc).timestamp() * 1000))
    assert {item.kind for item in ranked} == {"profile", "stable_preference", "ongoing_fact", "reusable_experience"}
    assert {item.card_id for item in ranked} == {"c0", "c1", "c2", "c3"}
    assert all(item.score > 0 for item in ranked)
    assert [item.rank for item in ranked] == [1, 2, 3, 4]
    assert "正文：" in ranked[0].rendered_content
    assert "card" not in ranked[0].as_dict()


def test_snapshot_is_nested_full_cards_and_has_no_six_hundred_token_clipping(tmp_path):
    storage, scope = _store(tmp_path)
    for number in range(32):
        _add_card(storage, scope, f"c{number:02}", quote="pytest evidence " * 40)
    ranked = rank_case_cards(storage, scope, "pytest", int(datetime.now(timezone.utc).timestamp() * 1000))
    snapshots = [cards_snapshot(ranked[:k], scope, "new-session") for k in (3, 6, 12, 20, 30)]
    assert len(snapshots[-1].cards) == 30
    for k, snapshot in zip((3, 6, 12, 20, 30), snapshots):
        assert [item.card_id for item in snapshot.cards] == [item.card_id for item in ranked[:k]]
        assert all(item.rendered_content in snapshot.render_experience() for item in ranked[:k])
    assert cards_snapshot((), scope, "no-card").render_experience() is None


class _AnswerModel:
    name = "offline-answer"
    model_name = "fake"

    def __init__(self):
        self.calls = []

    def chat(self, messages, tools=None, **kwargs):
        self.calls.append({"messages": messages, "tools": tools, "options": kwargs})
        return ModelResponse(text="本项目采用虚拟环境执行 pytest；未提供的实验结果未知。",
                             usage={"input_tokens": 100, "output_tokens": 15})


def test_answer_is_one_toolless_new_session_with_complete_cards_and_atomic_exposure(tmp_path):
    storage, scope = _store(tmp_path)
    import_prefix(storage, scope, _rows(), raw_hash="raw", end_seq=3, checkpoint_id="cp1")
    _add_card(storage, scope, "c1")
    _add_card(storage, scope, "p1", kind="stable_preference")
    ranked = rank_case_cards(storage, scope, "pytest", int(datetime.now(timezone.utc).timestamp() * 1000))
    model = _AnswerModel()
    result = answer_once(storage, scope, "pytest 怎么运行？", ranked, model, case_id="case-k3")
    assert result.result.completed and len(model.calls) == 1 and model.calls[0]["tools"] is None
    messages = model.calls[0]["messages"]
    assert messages[0] == {"role": "system", "content": CARD_ONLY_SYSTEM}
    assert [m for m in messages if m["role"] != "system"] == [
        {"role": "user", "content": "pytest 怎么运行？"},
        {"role": "user", "content": result.snapshot.render_experience()}]
    assert all(item.rendered_content in result.snapshot.render_experience() for item in ranked)
    assert all("missing dependency" not in str(message) for message in messages)
    assert len(result.snapshot.experience_entries) == 1
    assert storage.memory.get("c1").used_count == 1 and storage.memory.get("p1").used_count == 0
    assert storage.executions.get_record(result.turn_id) is not None
    assert not storage.memory_jobs.list(job_type="extract")
    with pytest.raises(ValueError, match="会话必须为空"):
        answer_once(storage, scope, "pytest 怎么运行？", ranked, model, case_id="case-k3")
    assert len(model.calls) == 1


def test_no_card_condition_does_not_expose_any_history_or_cards(tmp_path):
    storage, scope = _store(tmp_path)
    import_prefix(storage, scope, _rows(), raw_hash="raw", end_seq=3, checkpoint_id="cp1")
    _add_card(storage, scope, "hidden-card")
    model = _AnswerModel()
    result = answer_once(storage, scope, "没有卡时知道什么？", (), model)
    assert result.result.completed and len(model.calls) == 1
    assert [m["content"] for m in model.calls[0]["messages"]] == [CARD_ONLY_SYSTEM, "没有卡时知道什么？"]
    assert storage.memory.get("hidden-card").used_count == 0
    assert not storage.memory_jobs.list(job_type="reflection")


def test_insufficient_budget_fails_before_network_instead_of_silently_dropping_cards(tmp_path):
    storage, scope = _store(tmp_path)
    _add_card(storage, scope, "large", quote="pytest evidence " * 2000)
    ranked = rank_case_cards(storage, scope, "pytest", int(datetime.now(timezone.utc).timestamp() * 1000))
    model = _AnswerModel()
    result = answer_once(storage, scope, "pytest 怎么运行？", ranked, model, context_tokens=2200, output_tokens=1500)
    assert result.result.completed and len(model.calls) == 1


def test_feedback_only_does_not_extract_answer_or_treat_its_correctness_as_helpful(tmp_path):
    storage, scope = _store(tmp_path)
    _add_card(storage, scope, "c1")
    ranked = rank_case_cards(storage, scope, "pytest", int(datetime.now(timezone.utc).timestamp() * 1000))
    model = _AnswerModel()
    answer_once(storage, scope, "pytest 怎么运行？", ranked, model)
    before = [(job.job_id, job.status, job.attempt_count) for job in storage.memory_jobs.list(job_type="extract")]
    class Judge:
        id = "offline-judge"
        def judge_usage(self, requests):
            return [MemoryUsageResultItem(r.job_id, "yes", "helpful", "unproven_outcome",
                    tuple(e["reference"] for e in r.evidence)) for r in requests]
    feedback = drain_feedback(storage, Judge(), experience_model_key(model))
    assert feedback.ok and feedback.processed_jobs == 1
    after = [(job.job_id, job.status, job.attempt_count) for job in storage.memory_jobs.list(job_type="extract")]
    assert before == after
    card = storage.memory.get("c1")
    assert card.effective_count == 1 and card.helpful_count == 0 and card.harmful_count == 0
    with storage.db.read() as conn:
        effect = conn.execute("SELECT json_extract(result_json,'$.effect') FROM memory_jobs WHERE job_type='reflection'").fetchone()[0]
    assert effect == "unknown"
