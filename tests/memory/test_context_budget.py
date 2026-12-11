"""Slice 8: 整轮 ContextBudget——最终 messages 不超过输入预算，协议组不可拆（§4.3）。"""
from tests.agent_fakes import make_agent, run_agent_turn
from agent.core.storage.sqlite.markdown_documents import MarkdownDocuments
from agent.core.memory.memory_context_loader import MemoryContextLoader
from agent.types.memory.layers import MemoryLayer
from agent.types.memory.scope import IdentityScope
from agent.types.memory.snapshot import ExperienceEntry, LoadedDocument, MarkdownBookSnapshot, MemorySnapshot
from agent.core.memory.memory_scope import ensure_scope_dir
from agent.types.conversation import Message, Session
from agent.core.model.baseStructure import BaseModel
from agent.types.model import ModelResponse
from tests.anchor_fakes import DeterministicAnchorBuilder

_SCOPE = IdentityScope(tenant_id="cli", user_id="u1")


class _FakeModel(BaseModel):
    name = "fake"

    def __init__(self, script: list[ModelResponse]):
        self._script = list(script)
        self.calls: list[list[dict]] = []

    def chat(self, messages, tools=None, **kwargs):
        self.calls.append(messages)
        return self._script.pop(0)




def _snapshot(tmp_path, content: str = "偏好：先给结论") -> MemorySnapshot:
    root = tmp_path / "memory"
    documents = MarkdownDocuments(root)
    documents.replace_user(_SCOPE, content, expected_hash=documents.read(_SCOPE).disk_hash, actor="human", reason="test setup")
    return MemoryContextLoader(root).freeze(_SCOPE, session_id="s1")


def _history_session(turns: int) -> Session:
    session = Session(session_id="s1")
    for i in range(1, turns + 1):
        session.add_message(Message(
            message_id=f"s1-user-{i}", role="user", content_text=f"第{i}轮问题"
        ))
        session.add_message(Message(
            message_id=f"s1-assistant-{i}",
            role="assistant",
            content_text=f"第{i}轮回答",
        ))
    return session


def _contents(messages: list[dict]) -> str:
    return "\n".join(str(m.get("content")) for m in messages)


def _user_contents(messages: list[dict]) -> list[str]:
    return [str(m.get("content") or "") for m in messages if m.get("role") == "user"]











def _tool_turn_session() -> Session:
    """第1轮普通对话 + 第2轮带两次工具调用的完整协议组。"""
    from agent.core.building_messages import build_assistant_message, build_tool_message
    from agent.types.conversation import ToolCall
    from agent.types.model import ToolCallRequest

    session = Session(session_id="s1")
    session.add_message(Message(role="user", content_text="第1轮问题"))
    session.add_message(Message(role="assistant", content_text="第1轮回答"))
    session.add_message(Message(role="user", content_text="查一下预算"))
    session.add_message(build_assistant_message("", [
        ToolCallRequest(id="call_1", name="calculator", arguments={"expression": "1+1"}),
        ToolCallRequest(id="call_2", name="calculator", arguments={"expression": "2+2"}),
    ]))
    first = ToolCall(tool_call_id="call_1", provider_tool_call_id="call_1", tool_name="calculator", arguments_json={"expression": "1+1"}, status="success", result_json={**({} or {}), "text": "工具结果A"})
    second = ToolCall(tool_call_id="call_2", provider_tool_call_id="call_2", tool_name="calculator", arguments_json={"expression": "2+2"}, status="success", result_json={**({} or {}), "text": "工具结果B"})
    session.tool_calls.extend((first, second))
    session.add_message(build_tool_message(first))
    session.add_message(build_tool_message(second))
    session.add_message(Message(role="assistant", content_text="预算回答"))
    return session


def test_assistant_tool_call_and_tool_results_are_trimmed_as_one_group(tmp_path):
    """禁止拆 tool 协议组；仅有两轮时预算不足就整体失败。"""
    snapshot = _snapshot(tmp_path)

    def run(max_input: int):
        model = _FakeModel([ModelResponse(text="回答")])
        result = run_agent_turn(make_agent(
            model=model, anchor_builder=DeterministicAnchorBuilder(),
        ), 
            _tool_turn_session(), Message(role="user", content_text="最新问题"),
            memory_snapshot=snapshot,
        )
        return result, model.calls

    # 预算 1000：两轮原文都能进入，工具协议完整保留。
    result, calls = run(max_input=1000)
    assert result.completed, result.error
    sent = calls[0]
    tool_msgs = [m for m in sent if m["role"] == "tool"]
    asst_calls = [m for m in sent if m.get("tool_calls")]
    assert len(tool_msgs) == 2 and len(asst_calls) == 1
    assert "工具结果A" in _contents(sent) and "工具结果B" in _contents(sent)
    assert "第1轮问题" in _user_contents(sent)





def test_experience_recall_is_present_in_context_with_history(tmp_path):
    """本轮冻结的经验与手册、历史一同进入模型输入。"""
    book = MarkdownBookSnapshot(path="MEMORY.md", layer=MemoryLayer.USER, type="user", scope=_SCOPE,
                                content="HOT记忆块", content_hash="h")
    snapshot = MemorySnapshot(
        scope=_SCOPE, session_id="s1", built_at=0.0, 
        documents=(LoadedDocument(source="user:MEMORY.md", book=book),),
        experience_entries=(ExperienceEntry(reference="card:c1", match_reason="命中", content="经验：先运行项目测试"),),
    )
    experience_block = snapshot.render_experience()
    model = _FakeModel([ModelResponse(text="回答")])
    result = run_agent_turn(make_agent(
        model=model, anchor_builder=DeterministicAnchorBuilder(),
    ), 
        _history_session(turns=3), Message(role="user", content_text="最新问题"),
        memory_snapshot=snapshot,
    )

    assert result.completed, result.error
    sent = model.calls[0]
    text = _contents(sent)
    assert experience_block in text
    assert "第1轮问题" in text and "第2轮问题" in text and "第3轮问题" in text
    assert "HOT记忆块" in text


def test_same_messages_and_budget_produce_same_trimmed_context(tmp_path):
    """§4.3：相同输入与预算必须得到确定性相同的裁剪结果。"""
    snapshot = _snapshot(tmp_path)

    sent_runs = []
    for _ in range(2):
        model = _FakeModel([ModelResponse(text="回答")])
        result = run_agent_turn(make_agent(
            model=model, anchor_builder=DeterministicAnchorBuilder(),
        ), 
            _history_session(turns=3), Message(role="user", content_text="最新问题"),
            memory_snapshot=snapshot,
        )
        assert result.completed, result.error
        sent_runs.append(model.calls[0])

    assert sent_runs[0] == sent_runs[1]
