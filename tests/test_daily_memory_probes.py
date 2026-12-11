"""上下文展示探针只用本地模型与 MockTransport；验证真实装配和幂等续跑。"""
from copy import deepcopy
import json
import re

import httpx
import pytest

from agent.core import provider
from agent.types.model import ModelResponse, ToolCallRequest
from agent.types.tools import ToolInvocationContext
from scripts import daily_memory_probes as probes
from scripts.daily_memory_store import AuditedHttp, DailyStore
from scripts.daily_memory_tools import make_world




class ProbeModel:
    name = "offline"
    model_name = "probe-fixture"

    def __init__(self):
        self.calls = []

    def chat(self, messages, tools=None, **kwargs):
        self.calls.append(dict(messages=deepcopy(messages), tools=tools, options=kwargs))
        if "AnchorBuilder" in messages[0]["content"]:
            text = messages[1]["content"]
            source = re.search(r"### Source (m\d+) \| Role user[^\n]*\n(.*?)\n### End source", text, re.S)
            if source:
                identity, content = source[1], source[2][:100]
            else:
                reference = re.search(r"Fact (f\d+)|source_ref: (f\d+)", text)
                assert reference, text[:500]
                identity, content = next(value for value in reference.groups() if value), "保留已观察到的隔离执行事实"
            body = {slot: [] for slot in ("intent", "changes", "decisions", "next_steps", "excluded")}
            body["intent"] = [dict(text=content, source_message_ids=[identity], status="active")]
            return ModelResponse(text=json.dumps(body), usage=dict(input_tokens=23, output_tokens=12))
        text = next(message["content"] for message in reversed(messages) if message["role"] == "user")
        calls = []
        if messages[-1]["role"] == "user" and "不再调用工具" not in text:
            names = [tool["function"]["name"] for tool in tools or []]
            apply = re.search(r"operation=([^，]+)，parameters=(\{.*?\})", text)
            if apply:
                calls.append((next(name for name in names if name.endswith("_apply")),
                              dict(operation=apply[1], parameters=json.loads(apply[2]))))
            for name in names:
                if name.endswith("_inspect") and name in text:
                    calls.append((name, {}))
            sample = re.search(r"diagnostic_log\(sample=(\w+)\)", text)
            if sample:
                calls.append(("diagnostic_log", dict(sample=sample[1])))
            for name in names:
                if name.endswith("_verify") and name in text:
                    calls.append((name, {}))
        return ModelResponse(text="已依照实际工具结果记录，限制仍限当前模拟项目。" if not calls else "",
            tool_calls=[ToolCallRequest(id=f"call-{len(self.calls)}-{index}", name=name, arguments=args)
                        for index, (name, args) in enumerate(calls)],
            usage=dict(input_tokens=3100, output_tokens=11), finish_reason="tool_calls" if calls else "stop")


def mock_judge(monkeypatch):
    monkeypatch.setattr(provider, "JEVMODEL_API_KEY", "offline-only")
    def transport(request):
        body = json.loads(request.content)
        answers = {}
        for identity, question in body["questions"].items():
            answers[identity] = dict(choice="log", probabilities=dict(log=1.0)) if question["type"] == "choice" else dict(noul=0.1)
        return httpx.Response(200, json=dict(answers=answers, usage=dict(prompt_tokens=9, completion_tokens=3)))
    def audited(store, task, phase):
        client = AuditedHttp(store, task, phase)
        client.client.close()
        client.client = httpx.Client(transport=httpx.MockTransport(transport))
        return client
    monkeypatch.setattr(probes, "AuditedHttp", audited)


def test_diagnostic_logs_are_reproducible_state_observations_not_answer_keys():
    case = probes.build_display_probe_cases()[0]
    world = make_world(case)
    before = deepcopy(world.snapshot())
    tool = probes.DiagnosticLogTool(world)
    result = tool.execute(dict(sample="baseline"), context=ToolInvocationContext(turn_id="t1"))
    assert 2000 < len(result.text) < 16384
    assert result.output["environment"]["observations"] == dict(operation_executed=False)
    assert result.output["sample_rows"] == 96
    assert case["question"] not in result.text
    world.load_snapshot(before)
    assert tool.execute(dict(sample="baseline"), context=ToolInvocationContext()).text == result.text
    world.apply(world.definition["operation"], world.definition["constraints"])
    changed = tool.execute(dict(sample="after_change"), context=ToolInvocationContext())
    assert changed.output["environment"]["revision"] == 1
    assert changed.output["environment"]["observations"]["import_ok"] is True
    assert changed.output["sample_seed"] != result.output["sample_seed"]


def test_two_display_probes_use_formal_pipeline_and_resume_without_new_calls(tmp_path, monkeypatch):
    mock_judge(monkeypatch)
    store = DailyStore(tmp_path / "results.db")
    store.initialize()
    model = ProbeModel()
    report = probes.run_display_probes(tmp_path, model, store)
    assert len(report) == 2
    assert all(item["completed_turns"] == 6 for item in report)
    assert all(item["anchor_status"] == "actual" for item in report)
    assert all(item["context_jev_status"] == "actual" for item in report)
    assert all(item["actual_context_jev_decisions"] > 0 and item["actual_anchor_calls"] > 0 for item in report)
    with store.db() as db:
        assert db.execute("SELECT COUNT(*) FROM daily_tasks WHERE suite='display_probe' AND status='completed'").fetchone()[0] == 12
        before = db.execute("SELECT COUNT(*) FROM daily_calls").fetchone()[0]
        row = db.execute("SELECT result_json FROM daily_tasks ORDER BY rowid DESC LIMIT 1").fetchone()
        result = json.loads(row[0])
        assert result["world"]["state"]["verification"]["status"] == "passed"
        assert result["context"]
    model_calls = len(model.calls)
    assert probes.run_display_probes(tmp_path, model, store) == report
    assert len(model.calls) == model_calls
    with store.db() as db:
        assert db.execute("SELECT COUNT(*) FROM daily_calls").fetchone()[0] == before


def test_unconfirmed_probe_step_is_not_automatically_retried(tmp_path):
    store = DailyStore(tmp_path / "results.db")
    store.initialize()
    task = store.task(probes.build_display_probe_cases()[0]["case_id"], "display_probe", step=1)
    store.start(task)
    model = ProbeModel()
    with pytest.raises(RuntimeError, match="禁止自动再次付费"):
        probes.run_display_probes(tmp_path, model, store)
    assert model.calls == []


def test_probe_summary_does_not_fabricate_anchor_or_jev(tmp_path, monkeypatch):
    monkeypatch.setattr(provider, "JEVMODEL_API_KEY", None)
    def minimal(storage, scope, case, world, text, delegate, store, task, **kwargs):
        return dict(completed=True, answer="无工具结果", world=world.snapshot(), anchor=None,
                    context_jev={}, context=[], error=None)
    monkeypatch.setattr(probes, "run_execution_turn", minimal)
    store = DailyStore(tmp_path / "results.db")
    store.initialize()
    reports = probes.run_display_probes(tmp_path, ProbeModel(), store)
    assert all(item["anchor_status"] == "not_triggered" for item in reports)
    assert all(item["context_jev_status"] == "not_triggered_or_unconfigured" for item in reports)


def test_probe_without_api_usage_never_invents_token_pressure(tmp_path, monkeypatch):
    monkeypatch.setattr(provider, "JEVMODEL_API_KEY", None)
    class NoUsageModel(ProbeModel):
        def chat(self, *args, **kwargs):
            response = super().chat(*args, **kwargs)
            response.usage = {}
            return response
    store = DailyStore(tmp_path / "results.db")
    store.initialize()
    model = NoUsageModel()
    report = probes.run_display_probes(tmp_path, model, store)
    assert model.calls and all(item["anchor_status"] == "not_triggered" for item in report)
    with store.db() as db:
        assert db.execute("SELECT COUNT(*) FROM daily_calls WHERE input_tokens IS NOT NULL OR output_tokens IS NOT NULL").fetchone()[0] == 0
