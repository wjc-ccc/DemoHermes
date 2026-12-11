"""完整上下文快照：真实 Loop、失败迭代、冻结及 P3 回取。"""
import copy

from tests.agent_fakes import make_agent, run_agent_turn
from agent.core.event_bus import EventBus
from agent.core.perception.perception_engine import PerceptionBuilder
from agent.core.perception.perception_trace import PerceptionTrace
from agent.types.conversation import Message, Session
from agent.types.model import ModelResponse, ToolCallRequest
from agent.types.perception.result import PerceptionMetrics, PerceptionResult
from agent.types.tools import ToolCallResult, tool_output
from agent.core.tools.base import Tool
from tests.agent_fakes import ToolSet


class _LongTool(Tool):
    name = "long_output"
    description = "测试长工具输出"
    parameters = {"type": "object", "properties": {}}

    def execute(self, arguments, *, context):
        return ToolCallResult(ok=True, output=tool_output("HEAD-" + "全文内容" * 3000 + "-TAIL"))


class _TwoStepModel:
    def __init__(self):
        self.calls = []

    def chat(self, messages, tools=None, **kwargs):
        self.calls.append((copy.deepcopy(messages), copy.deepcopy(tools)))
        if len(self.calls) == 1:
            return ModelResponse(tool_calls=[ToolCallRequest(id="call-1", name="long_output", arguments={})])
        return ModelResponse(text="完成")


def test_each_iteration_sends_complete_request_but_only_saves_quality():
    model = _TwoStepModel()
    registry = ToolSet()
    registry.register(_LongTool())
    trace = PerceptionTrace()
    result = run_agent_turn(make_agent(model=model, tools=registry, perception_trace=trace), 
        Session(), Message(role="user", content_text="继续"))
    assert result.completed
    turn = trace.get(result.turn_id)
    assert [build.iteration for build in turn.builds] == [1, 2]
    assert model.calls[1][0][-1]["content"].endswith("-TAIL")
    assert len(model.calls[1][0][-1]["content"]) > 10000
    assert model.calls[1][1][0]["function"]["name"] == "long_output"
    payload = turn.model_dump(mode="json")
    assert set(payload) == {"trace_id", "builds"}
    assert all("metrics" not in build and build["error_text"] is None and "calls" in build for build in payload["builds"])
    assert "全文内容" not in str(payload) and "测试长工具输出" not in str(payload)
    assert trace.snapshot().n == 1


def test_quality_and_usage_are_owned_snapshots_without_content():
    from agent.types.perception.trace import ModelCallSnapshot
    trace = PerceptionTrace()
    result = PerceptionResult(messages=[{"role": "user", "content": "secret content"}],
        metrics=PerceptionMetrics(trace_id="t", admission_candidates=2))
    trace.record(result, iteration=1)
    usage = {"input_tokens": 10, "details": {"cache": 3}}
    trace.record_model_call("t", 1, ModelCallSnapshot(attempt=1, started_at=1, finished_at=2,
        duration_ms=1000, usage=usage))
    result.metrics.admission_candidates = 999
    usage["details"]["cache"] = 999
    returned = trace.get("t")
    usage["input_tokens"] = 999
    assert trace.get("t").builds[0].calls[0].input_token_count == 10
    assert trace.get("t").builds[0].calls[0].cached_input_tokens is None
    assert trace.get("t").metrics.admission_candidates == 2
    assert "secret content" not in trace.get("t").model_dump_json()
    assert trace.snapshot().readback_miss_rate is None


def test_failed_api_request_records_error_and_unknown_usage_without_request_body():
    class FailingModel:
        def chat(self, messages, tools=None, **kwargs):
            raise RuntimeError("model unavailable")
    trace = PerceptionTrace()
    result = run_agent_turn(make_agent(model=FailingModel(), perception_trace=trace,
        model_retries=0), Session(), Message(role="user", content_text="private request"))
    assert not result.completed
    build = trace.get(result.turn_id).builds[0]
    assert build.model_calls[0].error_text == "model unavailable"
    assert build.model_calls[0].input_token_count is None and build.model_calls[0].output_token_count is None
    assert "private request" not in build.model_dump_json()
