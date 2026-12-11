"""快照正文与轮次经验各自冻结，模型模块负责协议转换。"""
from copy import deepcopy
from types import SimpleNamespace

from agent.core.memory.memory_context_loader import MemoryContextLoader
from agent.core.model.claude import ClaudeModel
from agent.core.perception.perception_engine import PerceptionBuilder
from agent.types.prompt import PromptConfig
systemPrompt = PromptConfig().system_prompt
from agent.core.skills.registry import SkillRegistry
from agent.core.tools.base import Tool
from tests.agent_fakes import ToolSet
from agent.types.conversation import Message, Session
from agent.types.memory.scope import IdentityScope
from agent.types.memory.snapshot import ExperienceEntry
from agent.types.memory.source import TurnRecord
from agent.types.model import ModelResponse, ToolCallRequest
from agent.types.perception.anchor import AnchorConfig
from agent.types.perception.engine import PerceptionConfig
from agent.types.tools import ToolCallResult, ToolSnapshot
from tests.agent_fakes import make_agent, run_agent_turn
from tests.anchor_fakes import DeterministicAnchorBuilder
from tests.perception_fakes import build_context


class _Echo(Tool):
    name = "echo"
    description = "回显"
    parameters = {"type": "object", "properties": {}}

    def execute(self, arguments, *, context):
        return ToolCallResult(ok=True, output={"text": "echoed"})


class _TwoStepModel:
    name = "fake"

    def __init__(self):
        self.tools = []

    def chat(self, messages, tools=None, **kwargs):
        self.tools.append(tools)
        if any(message["role"] == "tool" for message in messages):
            return ModelResponse(text="完成")
        return ModelResponse(tool_calls=[ToolCallRequest(id="c1", name="echo", arguments={})])


def _skills(tmp_path):
    folder = tmp_path / "skills" / "flow"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        "---\nname: flow\ndescription: 整理流程\nsource: system\n---\n\n# 步骤\n", encoding="utf-8")
    return SkillRegistry(skill_dirs=[tmp_path / "skills"])


def _memory(tmp_path):
    scope = IdentityScope(tenant_id="cli", user_id="u1")
    book = tmp_path / "memory" / scope.storage_key / "MEMORY.md"
    book.parent.mkdir(parents=True)
    book.write_text("用户偏好中文", encoding="utf-8")
    snapshot = MemoryContextLoader(tmp_path / "memory").freeze(scope, session_id="s")
    return snapshot.model_copy(update={"experience_entries": (
        ExperienceEntry(reference="card:c1", match_reason="命中", content="先运行测试"),)})


def test_same_snapshot_renders_identical_bytes(tmp_path):
    memory = _memory(tmp_path)
    skills = _skills(tmp_path).freeze()
    assert memory.render() == memory.render()
    assert memory.render_experience() == memory.render_experience()
    assert skills.render() == skills.render()
    assert [block.kind for block in memory.render()] == ["memory_manual"]


def test_perception_orders_blocks_and_preserves_turn_experience(tmp_path):
    memory = _memory(tmp_path)
    skills = _skills(tmp_path).freeze()
    session = Session(session_id="s")
    session.add_message(Message(role="user", content_text="问题"))
    session.add_message(Message(role="user", source_type="system_injected", content_text=memory.render_experience()))
    messages = PerceptionBuilder().build(
        session, snapshots=(skills, memory), ephemeral_prompt="渠道提示").messages
    assert [message["content"] for message in messages[:-2]] == [
        systemPrompt, memory.render_manual(), skills.render()[0].content, "渠道提示"]
    assert messages[-2:] == [
        {"role": "user", "content": "问题"},
        {"role": "user", "content": memory.render_experience()},
    ]
    loaded = PerceptionBuilder()._load(session, blocks=(), ephemeral_prompt=None)
    assert len(loaded.history_turns) == 1
    assert [item.priority.name for item in loaded.history_turns[0]] == ["P0", "P1"]


def test_tool_snapshot_is_frozen_once_and_sent_on_every_iteration(tmp_path):
    registry = ToolSet()
    registry.register(_Echo())
    model = _TwoStepModel()
    loop = make_agent(model=model, tools=registry)
    calls = []
    bind = loop.tools.bind

    def counted(context, *, policy=None):
        calls.append(context)
        return bind(context, policy=policy)

    loop.tools.bind = counted
    result = run_agent_turn(loop, Session(session_id="s"), Message(role="user", content_text="回显一下"))
    assert result.completed
    assert len(calls) == 1
    assert len(model.tools) == 2
    assert model.tools[0] == model.tools[1] == [
        {"type": "function", "function": {"name": "echo", "description": "回显", "parameters": _Echo.parameters}}]


def test_tool_snapshot_owns_parameters_and_does_not_expose_them():
    parameters = {"type": "object", "properties": {"value": {"type": "string"}}}
    snapshot = ToolSnapshot(schemas=({"type": "function", "function": {"name": "echo", "description": "回显", "parameters": parameters}},))
    expected = deepcopy(snapshot.render())
    parameters["properties"]["value"]["type"] = "integer"
    assert snapshot.render() == expected

    session = Session(session_id="s")
    session.add_message(Message(role="user", content_text="回显"))
    result = PerceptionBuilder().build(session, snapshots=(snapshot,))
    result.tool_schemas[0]["function"]["parameters"]["properties"]["value"]["type"] = "boolean"
    assert snapshot.render() == expected


def test_p2_snapshot_bodies_are_selected(tmp_path):
    session = Session(session_id="s")
    session.add_message(Message(role="user", content_text="问题"))
    memory = _memory(tmp_path)
    skills = _skills(tmp_path).freeze()
    result, _, _, result_records, _ = build_context(PerceptionBuilder(config=PerceptionConfig(
        p0_kinds=frozenset(("system_prompt",)), p1_kinds=frozenset(),
    )), session, snapshots=(memory, skills))

    content = "\n".join(message["content"] for message in result.messages)
    assert "用户偏好中文" in content and "整理流程" in content
    records = [record for record in result_records if record.kind in {"memory_manual", "skill"}]
    assert len(records) == 2
    assert all(record.decision == "selected" for record in records)


def test_anthropic_request_keeps_experience_prefix_after_session_reload(tmp_path, monkeypatch, session_store):
    requests = []

    def post(url, **kwargs):
        requests.append(deepcopy(kwargs["json"]))
        return SimpleNamespace(status_code=200, json=lambda: {
            "content": [{"type": "text", "text": "完成"}], "stop_reason": "end_turn",
        })

    monkeypatch.setattr("agent.core.model.claude.httpx.post", post)
    loop = make_agent(model=ClaudeModel(api_key="test", base_url="https://example.invalid"))
    memory = _memory(tmp_path)
    session = session_store.get_or_create("prefix", scope=memory.scope)
    memory = memory.model_copy(update={"session_id": session.session_id})
    user = Message(role="user", content_text="问题一")
    turn = run_agent_turn(loop, session, user, memory_snapshot=memory)
    assert turn.completed
    session_store.commit_turn(session, TurnRecord(
        turn_id=turn.turn_id, session_id=session.session_id, user_message_id=user.message_id,
        status="completed", started_at=user.created_at, finished_at=user.created_at + 1,
    ), scope=memory.scope)
    session = session_store.get_session(session.session_id)
    second_memory = memory.model_copy(update={"experience_entries": (
        ExperienceEntry(reference="card:c2", match_reason="命中", content="另一条经验"),)})
    assert run_agent_turn(loop, session, Message(role="user", content_text="问题二"), memory_snapshot=second_memory).completed

    first, second = requests
    assert second["system"] == first["system"]
    assert second["messages"][:len(first["messages"])] == first["messages"]
    assert session.messages[0].content_text == "问题一"
    injected = [message for message in session.messages if message.source_type == "system_injected"]
    assert len(injected) == 2
    assert "先运行测试" in injected[0].content_text
    assert "另一条经验" in injected[1].content_text


def test_experience_is_compressed_with_its_user_turn():
    session = Session(session_id="s", last_input_tokens=10)
    for index in range(3):
        session.add_message(Message(role="user", content_text=f"question {index}"))
        session.add_message(Message(role="user", source_type="system_injected", content_text=f"experience {index}"))
        session.add_message(Message(role="assistant", content_text=f"answer {index}"))
    session.add_message(Message(role="user", content_text="current question"))
    session.add_message(Message(role="user", source_type="system_injected", content_text="current experience"))
    result, _, _, result_records, _ = build_context(PerceptionBuilder(
        config=PerceptionConfig(anchor_config=AnchorConfig(compression_trigger_tokens=10, keep_recent_turns=1)),
        anchor_builder=DeterministicAnchorBuilder(),
    ), session)

    assert session.context_anchor.covered_turn_count == 2
    assert [message["content"] for message in result.messages if message["role"] == "user"] == [
        "question 2", "experience 2", "current question", "current experience",
    ]
    assert all(record.decision != "dropped" for record in result_records)


def test_model_module_sends_native_anthropic_tool_exchange(monkeypatch):
    requests = []

    def post(url, **kwargs):
        requests.append(deepcopy(kwargs["json"]))
        payload = {
            "content": [{"type": "tool_use", "id": "call1", "name": "echo", "input": {}}],
            "stop_reason": "tool_use",
        } if len(requests) == 1 else {
            "content": [{"type": "text", "text": "完成"}], "stop_reason": "end_turn",
        }
        return SimpleNamespace(status_code=200, json=lambda: payload)

    monkeypatch.setattr("agent.core.model.claude.httpx.post", post)
    registry = ToolSet()
    registry.register(_Echo())
    loop = make_agent(model=ClaudeModel(api_key="test", base_url="https://example.invalid"), tools=registry)
    assert run_agent_turn(loop, Session(session_id="s"), Message(role="user", content_text="回显")).completed

    assert requests[0]["tools"] == [{"name": "echo", "description": "回显", "input_schema": _Echo.parameters}]
    assistant, result = requests[1]["messages"][-2:]
    assert assistant == {"role": "assistant", "content": [
        {"type": "tool_use", "id": "call1", "name": "echo", "input": {}},
    ]}
    assert result == {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "call1", "content": "echoed"},
    ]}
