from __future__ import annotations

import time

import pytest

from agent.core.memory.memory import Memory
from types import SimpleNamespace
from agent.types.channel import InboundEvent, SessionSource
from agent.types.memory.experience import experience_model_key
from agent.core.storage.sqlite.memory_retrieval import MemoryRetriever
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.core.memory.tools import MemoryReadTool, MemorySearchTool
from tests.agent_fakes import ToolSet
from agent.types.conversation import Message
from agent.types.memory.items import UserMemoryItem, content_sha256
from agent.types.memory.scope import IdentityScope
from agent.types.memory.snapshot import ExperienceEntry, MemorySnapshot
from agent.types.memory.source import TurnRecord
from agent.types.model import ModelResponse, ToolCallRequest
from agent.types.tools import ToolInvocationContext
from tests.agent_fakes import make_agent


def _storage(tmp_path):
    storage = RuntimeStorage.open(tmp_path / "agent.db")
    scope = IdentityScope(tenant_id="cli", user_id="manual-user")
    card = UserMemoryItem(card_id="manual-card",kind="reusable_experience",scope_key=scope.storage_key,
        payload=dict(applicability="该项目解释器缺少依赖时",action="使用项目虚拟环境执行pytest",outcome="一次测试通过",limitations="仅这个项目的一次观察",outcome_status="success"),
        keywords=("pytest","依赖","虚拟环境"))
    storage.memory.put(card)
    return storage, scope, card


class _Model:
    name = "fake"
    model_name = "manual-model"

    def __init__(self, *, reads=1, search=False, fail=False):
        self.reads, self.search, self.fail, self.calls = reads, search, fail, 0

    def chat(self, messages, tools=None, **kwargs):
        self.calls += 1
        if self.calls <= self.reads:
            name = "memory_search" if self.search else "memory_read"
            arguments = {"query": "card:manual-card"} if self.search else {"reference": "card:manual-card"}
            return ModelResponse(tool_calls=[ToolCallRequest(id=f"protocol-{self.calls}", name=name, arguments=arguments)])
        if self.fail:
            raise RuntimeError("offline simulated provider failure")
        return ModelResponse(text="已核对建议，本项目使用虚拟环境。")


def _run(storage, scope, *, model=None, transform=None, snapshot=None, max_iterations=5, commit=True):
    model = model or _Model()
    memory = Memory(storage, SimpleNamespace(get=lambda: model),
                    root=storage.db.path.parent / "memory", project_root=storage.db.path.parent)
    tools = ToolSet(*(tool for tool in memory.get_tools() if tool.name in {"memory_read", "memory_search"}))
    agent = make_agent(model=model, tools=tools, store=storage.sessions, memory=memory,
                       model_retries=0, max_iterations=max_iterations)
    memory.freeze = lambda scope, *, session_id, query="": (
        snapshot.model_copy(update={"session_id": session_id}) if snapshot is not None else None)
    if transform:
        build = agent.perception.build
        def transformed(*args, **kwargs):
            result = build(*args, **kwargs)
            return result.model_copy(update={"messages": transform(result.messages)})
        agent.perception.build = transformed
    original = storage.sessions.commit_turn
    commits = []
    def save(session, turn, **options):
        commits.append((session, turn))
        if commit:
            original(session, turn, **options)
    storage.sessions.commit_turn = save
    try:
        result = agent.run_turn("manual-session", InboundEvent(text="如何在此项目运行pytest？",
            source=SessionSource(channel="cli", user_id=scope.user_id, chat_id="manual-session")))
    finally:
        storage.sessions.commit_turn = original
    session, turn = commits[-1]
    return result, session, turn, model


def test_card_read_binds_revision_in_data_without_exposing_internal_snapshot(tmp_path):
    storage, scope, _ = _storage(tmp_path)
    retriever = MemoryRetriever(storage.db)
    page = retriever.read(scope, "card:manual-card", offset=3, limit=40)
    assert page.card_revision == 1 and page.offset == 3
    result = MemoryReadTool(retriever).execute({"reference": "card:manual-card"},
        context=ToolInvocationContext(memory_scope=scope))
    assert result.output["card_revision"] == 1
    assert "card_snapshot" not in result.output and "card_revision" not in result.text


def test_manual_card_read_counts_only_when_sent_in_next_model_request(tmp_path):
    storage, scope, _ = _storage(tmp_path)
    result, session, turn, model = _run(storage, scope)
    assert result.completed and storage.memory.get("manual-card").used_count == 1
    row = storage.memory_jobs.list(job_type="reflection")[0]
    assert row.input["first_iteration"]==2 and row.input["after_seq"]==2
    assert row.input["visible_content"]==session.tool_calls[0].text


def test_exposure_is_only_staged_until_turn_commit(tmp_path):
    storage, scope, _ = _storage(tmp_path)
    result, session, turn, model = _run(storage, scope, commit=False)
    assert result.completed and storage.memory.get("manual-card").used_count == 0
    source = next(message for message in session.messages if message.message_id == turn.user_message_id)
    assert len(source.memory_exposures) == 1
    assert storage.executions.get_record(turn.turn_id) is None
    with storage.db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM memory_jobs WHERE job_type='reflection'").fetchone()[0] == 0
    storage.sessions.commit_turn(session, turn, scope=scope)
    assert storage.memory.get("manual-card").used_count == 1
    assert len(storage.memory_jobs.list(job_type="reflection"))==1


def test_commit_failure_rolls_back_exposure_counts_facts_and_feedback_job(tmp_path, monkeypatch):
    storage, scope, _ = _storage(tmp_path)
    _, session, turn, _ = _run(storage, scope, commit=False)
    record = storage.memory_jobs.record_exposure
    def fail_feedback(*args,**kwargs):
        raise RuntimeError("simulated outbox failure")
    monkeypatch.setattr(storage.memory_jobs,"record_exposure",fail_feedback)
    with pytest.raises(RuntimeError, match="simulated outbox failure"):
        storage.sessions.commit_turn(session, turn, scope=scope)
    assert storage.memory.get("manual-card").used_count == 0
    assert storage.executions.get_record(turn.turn_id) is None
    with storage.db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM memory_jobs WHERE job_type='reflection'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE turn_id=?", (turn.turn_id,)).fetchone()[0] == 0
    assert not storage.memory_jobs.list(job_type="reflection")
    monkeypatch.setattr(storage.memory_jobs,"record_exposure",record)
    storage.sessions.commit_turn(session, turn, scope=scope)
    storage.sessions.commit_turn(session, turn, scope=scope)
    assert storage.memory.get("manual-card").used_count == 1
    with storage.db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM memory_jobs WHERE job_type='reflection'").fetchone()[0] == 1
    assert len(storage.memory_jobs.list(job_type="reflection")) == 1


@pytest.mark.parametrize("mode", ["trim", "wrong_protocol", "search", "failure", "no_next_request"])
def test_unseen_trimmed_search_or_failed_request_does_not_count(tmp_path, mode):
    storage, scope, _ = _storage(tmp_path)
    transform = None
    if mode in {"trim", "wrong_protocol"}:
        def transform(messages):
            return [{**m, **({"content": "[已省略]"} if mode == "trim" else {"tool_call_id": "different"})}
                    if m.get("role") == "tool" else m for m in messages]
    _run(storage, scope, model=_Model(search=mode == "search", fail=mode == "failure"),
         transform=transform, max_iterations=1 if mode == "no_next_request" else 5)
    assert storage.memory.get("manual-card").used_count == 0


def test_repeated_manual_reads_and_auto_recall_share_turn_deduplication(tmp_path):
    storage, scope, card = _storage(tmp_path)
    text = "自动展示的项目虚拟环境建议"
    snapshot = MemorySnapshot(scope=scope, session_id="pending", built_at=time.time(), 
        experience_entries=(ExperienceEntry(reference=f"card:{card.card_id}", match_reason="命中", content=text,
            card_id=card.card_id, revision=card.revision),))
    _, _, turn, model = _run(storage, scope, model=_Model(reads=2), snapshot=snapshot)
    assert storage.memory.get(card.card_id).used_count == 1
    rows = storage.memory_jobs.list(job_type="reflection")
    assert len(rows)==1 and rows[0].input["first_iteration"]==1
