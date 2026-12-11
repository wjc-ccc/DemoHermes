from agent.core.agent_loop_trace import AgentLoopTrace
from agent.core.building_messages import build_tool_message, build_assistant_message
from agent.core.event_bus import EventBus
from agent.core.perception.perception_trace import PerceptionTrace
from agent.core.tools.execution import _ExecutionPipeline
from agent.types.model import ToolCallRequest
from agent.types.tools import ToolCallResult, ToolInvocationContext, tool_output


def dispatch(result):
    class _Tool:
        def execute(self, arguments, *, context):
            return result

    class _Catalog:
        def get(self, name):
            return _Tool()

        def list_tools(self):
            return ["custom_probe"]

    pipeline = _ExecutionPipeline(AgentLoopTrace(EventBus(), PerceptionTrace()), catalog=_Catalog())
    return pipeline.execute(
        [ToolCallRequest(id="provider", name="custom_probe", arguments={})],
        ToolInvocationContext(),
    )[0]


def test_structured_only_result_is_readable_without_losing_machine_fields():
    data = {"rows": [{"name": "样本", "count": 3}], "finished": True}
    record = dispatch(ToolCallResult(ok=True, output={"rows": data["rows"], "finished": True, "text": ""}))
    message = build_tool_message(record)
    assert {key: value for key, value in record.result_json.items() if key != "text"} == data
    assert message.content_text == record.text
    assert "工具：custom_probe" in message.content_text
    assert "name: 样本" in message.content_text and "count: 3" in message.content_text
    assert not message.content_text.lstrip().startswith("{")


def test_explicit_json_file_text_keeps_its_original_bytes():
    raw = '{\n  "filename": "原文.json", "value": 3\n}\n'
    record = dispatch(ToolCallResult(ok=True, output=tool_output(raw, path="原文.json")))
    assert record.text == raw and record.result_json["text"] == raw
    assert record.result_json["path"] == "原文.json"
    assert build_tool_message(record).content_text == raw


def test_error_only_tool_fact_remains_searchable_and_readable_after_restart(tmp_path):
    from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
    from agent.core.storage.sqlite.memory_retrieval import MemoryRetriever
    from agent.types.conversation import Session, Message, ToolCall
    from agent.types.memory.scope import IdentityScope
    from agent.types.memory.source import TurnRecord
    storage = RuntimeStorage.open(tmp_path / "agent.db")
    scope = IdentityScope(user_id="u1")
    session = Session()
    user = session.add_message(Message(role="user", content_text="读取这份受保护的诊断资料。"))
    session.add_message(build_assistant_message("", [ToolCallRequest(id="provider", name="read", arguments={})]))
    record = ToolCall(tool_call_id="fact", provider_tool_call_id="provider", session_id=session.session_id,
                      tool_name="read", status="error", error_text="readonly denied", arguments_json={})
    session.tool_calls.append(record)
    session.add_message(build_tool_message(record))
    turn = TurnRecord(turn_id="turn", session_id=session.session_id, user_message_id=user.message_id,
                      started_at=1, finished_at=2, status="completed")
    storage.sessions.commit_turn(session, turn, scope=scope)
    retriever = MemoryRetriever(RuntimeStorage.open(tmp_path / "agent.db").db)
    assert [hit.reference for hit in retriever.search(scope, "readonly denied", source="raw")] == ["tool:fact"]
    assert retriever.read(scope, "tool:fact").content == "readonly denied"
    assert retriever.read(IdentityScope(user_id="u2"), "tool:fact") is None
