"""邮件轮次只通知：toolset=notify 不向模型暴露任何工具。"""
from agent.core.action.storage.migrations import schema_directory
from agent.core.gateway.session_key import build_session_key
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.core.tools.calculator_tools import CalculatorTool
from agent.core.tools.module import Tools
from agent.types.action.policy import AssemblyPolicy
from agent.types.channel import InboundEvent, SessionSource
from agent.types.model import ModelResponse
from agent.types.tools import ToolInvocationContext
from tests.agent_fakes import ToolSet, make_agent, make_gateway


def _tools(storage):
    tools = Tools(database=storage.db)
    tools.load(ToolSet(CalculatorTool()))
    tools.prepare()
    return tools


def test_mail_metadata_selects_notify_toolset(tmp_path):
    seen = {}

    class Model:
        name = "mock"

        def chat(self, messages, tools=None, **kwargs):
            seen["tools"] = tools
            return ModelResponse(text="提醒")

    storage = RuntimeStorage.open(tmp_path / "agent.db", extra_schema_dirs=(schema_directory(),))
    tools = _tools(storage)
    agent = make_agent(model=Model(), tools=tools, store=storage.sessions)
    gateway = make_gateway(agent=agent, workers=1)
    source = SessionSource(channel="feishu", chat_id="oc_1", chat_type="dm", user_id="ou_1")
    reply = gateway._handle(
        build_session_key(source),
        InboundEvent(text="新邮件", source=source, metadata={"toolset": "notify"}),
    )
    assert reply.text == "提醒"
    assert not seen["tools"]


def test_notify_toolset_exposes_no_tools(tmp_path):
    storage = RuntimeStorage.open(tmp_path / "agent.db", extra_schema_dirs=(schema_directory(),))
    tools = _tools(storage)
    bound = tools.bind(
        ToolInvocationContext(session_id="s", turn_id="t", source_message_id="m"),
        policy=AssemblyPolicy(toolset="notify"),
    )
    assert bound.snapshot.schemas == ()
