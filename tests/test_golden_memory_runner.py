"""检查真实调用前的隔离、记账和断点保护，不使用网络。"""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import sys
import threading
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import run_golden_memory as runner
from agent.types.model import ModelResponse


class FakeModel:
    name = "doubao"
    model_name = "deepseek-v4-flash"
    requests = []

    def __init__(self, *_args):
        self.requests = []

    def chat(self, messages, tools=None, **options):
        self.requests.append((messages, tools, options))
        return ModelResponse(text="已按要求保留草稿。", raw={"content": [{"text": "已按要求保留草稿。"}]},
            usage={"input_tokens": 29, "output_tokens": 8})


@pytest.fixture
def store(tmp_path):
    result = runner.MemoryEvalStore(tmp_path / "results.db")
    result.initialize()
    question = {"text": "怎样处理？", "reference_answer": "保留草稿", "required_facts": [{"id": "f1", "any_of": ["草稿"]}], "forbidden_claims": []}
    with result.db() as db:
        db.execute("INSERT INTO questions VALUES('q',?)", (json.dumps(question),))
        db.execute("INSERT INTO raw_versions VALUES('raw','scene','short')")
        db.execute("INSERT INTO eval_runs VALUES('run','hash','{}','prepared',NULL,1,NULL)")
        db.execute("INSERT INTO eval_tasks(task_id,run_id,question_id,raw_hash,variant,condition,status,requested_k) VALUES('task','run','q','raw','short','k3','pending',3)")
    return result


def test_actual_call_is_recorded_and_duplicate_main_is_rejected(store, monkeypatch):
    monkeypatch.setattr(runner, "DoubaoModel", FakeModel)
    model = runner.AuditedModel(store, "task", threading.Event(), purpose="main", question="怎样处理？")
    messages = [{"role": "system", "content": "统一系统提示"}, {"role": "user", "content": "怎样处理？"}]
    model.chat(messages)
    with pytest.raises(ValueError, match="已有主模型请求"):
        model.chat(messages)
    with store.db() as db:
        calls = list(db.execute("SELECT status,input_tokens,output_tokens FROM eval_calls"))
        saved = db.execute("SELECT input_hash FROM eval_tasks").fetchone()[0]
    assert [tuple(c) for c in calls] == [("completed", 29, 8)]
    assert saved == runner.digest(messages)
    assert len(model.delegate.requests) == 1


@pytest.mark.parametrize("messages,tools", [
    ([{"role": "user", "content": "旧问题"}, {"role": "user", "content": "怎样处理？"}], None),
    ([{"role": "assistant", "content": "原文答案"}, {"role": "user", "content": "怎样处理？"}], None),
    ([{"role": "user", "content": "怎样处理？"}], [{"type": "function"}]),
])
def test_hidden_history_or_tools_are_rejected_before_billing(store, monkeypatch, messages, tools):
    monkeypatch.setattr(runner, "DoubaoModel", FakeModel)
    model = runner.AuditedModel(store, "task", threading.Event(), purpose="main", question="怎样处理？")
    with pytest.raises(ValueError):
        model.chat(messages, tools)
    assert not model.delegate.requests
    with store.db() as db:
        assert db.execute("SELECT COUNT(*) FROM eval_calls").fetchone()[0] == 0


def test_missing_full_card_fails_before_network(store, monkeypatch):
    monkeypatch.setattr(runner, "DoubaoModel", FakeModel)
    selected = [SimpleNamespace(card_id="card", rendered_content="条件：只在本次草稿中适用。")]
    model = runner.AuditedModel(store, "task", threading.Event(), purpose="main", question="怎样处理？", selected=selected)
    with pytest.raises(ValueError, match="卡片未完整"):
        model.chat([{"role": "system", "content": "草稿"}, {"role": "user", "content": "怎样处理？"}])
    assert not model.delegate.requests


def test_quota_failure_preserves_unknown_usage_and_stops_dispatch(store, monkeypatch):
    class Failing(FakeModel):
        def chat(self, *_args, **_kwargs):
            raise RuntimeError("http 429 rate limit")
    monkeypatch.setattr(runner, "DoubaoModel", Failing)
    stop = threading.Event()
    model = runner.AuditedModel(store, "task", stop, purpose="main", question="怎样处理？")
    with pytest.raises(RuntimeError):
        model.chat([{"role": "user", "content": "怎样处理？"}])
    assert stop.is_set()
    with store.db() as db:
        call = db.execute("SELECT status,input_tokens,output_tokens FROM eval_calls").fetchone()
    assert tuple(call) == ("failed", None, None)


def test_extraction_cost_is_recorded_as_single_phase(store, monkeypatch):
    from agent.types.prompt import PromptConfig
    memoryCardExtractionPrompt = PromptConfig().memory_extraction_prompt
    monkeypatch.setattr(runner, "DoubaoModel", FakeModel)
    model = runner.AuditedModel(store, "task", threading.Event(), purpose="memory_extract")
    model.chat([{"role": "system", "content": memoryCardExtractionPrompt}, {"role": "user", "content": "来源"}])
    with store.db() as db:
        assert [r[0] for r in db.execute("SELECT purpose FROM eval_calls ORDER BY started_at")] == ["memory_extract"]


def test_sqlite_backup_includes_committed_wal_and_never_overwrites(tmp_path):
    source, destination = tmp_path / "source.db", tmp_path / "seed.db"
    connection = sqlite3.connect(source)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("CREATE TABLE facts(value TEXT)")
    connection.execute("INSERT INTO facts VALUES('checkpoint-visible')")
    connection.commit()
    runner.backup_database(source, destination)
    with sqlite3.connect(destination) as db:
        assert db.execute("SELECT value FROM facts").fetchone()[0] == "checkpoint-visible"
    with pytest.raises(FileExistsError):
        runner.backup_database(source, destination)
    connection.close()


def test_invalid_grade_quote_stays_unknown_and_is_not_rebilled(store, monkeypatch):
    class BadQuote(FakeModel):
        def chat(self, *_args, **_kwargs):
            data = {"facts": [{"id": "f1", "status": "present", "quote": "虚构的回答引文"}],
                    "material_error": False, "forbidden_asserted": False}
            return ModelResponse(text=json.dumps(data), raw=data, usage={"input_tokens": 40, "output_tokens": 30})
    monkeypatch.setattr(runner, "DoubaoModel", BadQuote)
    with store.db() as db:
        db.execute("UPDATE eval_tasks SET status='answered',answer='保留草稿' WHERE task_id='task'")
        question = json.loads(db.execute("SELECT question_json FROM questions").fetchone()[0])
    runner.score_answer(store, "task", question, threading.Event())
    runner.score_answer(store, "task", question, threading.Event())
    with store.db() as db:
        score = db.execute("SELECT status,correct FROM eval_scores").fetchone()
        assert tuple(score) == ("unknown", None)
        assert db.execute("SELECT COUNT(*) FROM eval_calls WHERE purpose='scoring'").fetchone()[0] == 1
        assert db.execute("SELECT answer FROM eval_tasks").fetchone()[0] == "保留草稿"


def test_secret_redaction_includes_custom_memory_keys(monkeypatch):
    monkeypatch.setenv("MEMORY_JEV_API_KEY", "private-value-for-test")
    assert "private-value-for-test" not in runner.redact_error("auth rejected private-value-for-test")
