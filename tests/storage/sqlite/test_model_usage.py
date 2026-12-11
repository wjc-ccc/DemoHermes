"""Real Loop call attempts must survive turn commit and restart."""
from agent.core.perception.perception_trace import PerceptionTrace
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.types.conversation import Message
from agent.types.model import ModelResponse, ToolCallRequest
from agent.core.gateway.session_key import build_session_key
from agent.types.channel import InboundEvent, SessionSource
from tests.core.test_perception_context import _LongTool
from tests.agent_fakes import ToolSet, make_agent, run_agent_turn


def test_real_usage_from_all_iterations_is_committed_and_restored(tmp_path):
    class Model:
        name = "offline-provider"
        model_name = "fixture-model"
        def chat(self, messages, tools=None, **kwargs):
            if messages[-1]["role"] == "tool":
                return ModelResponse(text="done", finish_reason="stop",
                                     raw={"id":"response-2","model":"served-fixture","system_fingerprint":"fp-1"},
                                     usage={"input_tokens": 20, "output_tokens": 5, "cache_read_input_tokens": 7})
            return ModelResponse(tool_calls=[ToolCallRequest(id="call", name="long_output")],
                                 usage={"prompt_tokens": 10, "completion_tokens": 3})
    storage = RuntimeStorage.open(tmp_path / "agent.db")
    tools = ToolSet()
    tools.register(_LongTool())
    trace = PerceptionTrace()
    agent = make_agent(model=Model(), tools=tools, perception_trace=trace, store=storage.sessions)
    source = SessionSource(channel="cli", chat_id="usage", user_id="usage-user")
    result = agent.run_turn(build_session_key(source, agent_id=agent.agent_id),
                            InboundEvent(text="check", source=source))
    assert result.completed
    assert trace.get(result.turn_id).input_token_count == 37
    assert trace.get(result.turn_id).output_token_count == 8
    reopened = RuntimeStorage.open(storage.db.path)
    restored = reopened.executions.get_turn(result.turn_id)
    assert restored["input_token_count"] == 37
    assert restored["output_token_count"] == 8
    calls = [call for build in restored["perception_trace"]["builds"] for call in build["calls"]]
    assert len(calls) == 2
    assert all(call["provider"] == "offline-provider" for call in calls)
    assert [call["model"] for call in calls] == ["fixture-model", "served-fixture"]
    assert calls[1]["cached_input_tokens"] == 7
    assert calls[1]["finish_reason"] == "stop"
    assert "response_id" not in calls[1] and "served_model" not in calls[1]
    with reopened.db.read() as conn:
        assert conn.execute("SELECT input_token_count,output_token_count FROM turns WHERE turn_id=?",
                            (result.turn_id,)).fetchone() == (37, 8)


def test_retry_attempt_is_recorded_and_unknown_usage_is_not_zero():
    class Model:
        count = 0
        def chat(self, messages, tools=None, **kwargs):
            self.count += 1
            if self.count == 1:
                raise RuntimeError("transient error")
            return ModelResponse(text="done", usage={"prompt_tokens": 10, "completion_tokens": 2})
    trace = PerceptionTrace()
    from agent.types.conversation import Session
    result = run_agent_turn(make_agent(model=Model(), perception_trace=trace, model_retries=1),
                            Session(), Message(role="user", content_text="retry"))
    turn = trace.get(result.turn_id)
    assert result.completed
    assert len(turn.builds[0].model_calls) == 2
    assert turn.builds[0].model_calls[0].error_text == "transient error"
    assert turn.builds[0].model_calls[1].error_text is None
    assert turn.input_token_count is None
    assert turn.output_token_count is None
