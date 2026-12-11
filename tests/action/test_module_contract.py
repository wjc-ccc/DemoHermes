"""工具模块的公开加载、冻结和调用契约。"""
from dataclasses import replace
import pytest
from agent.core.tools.base import Tool
from agent.core.tools.module import Tools
from agent.types.action.policy import ToolPolicy
from agent.types.tools import ActionContract, ToolCallResult, ToolInvocationContext
from conftest import Provider


class Echo(Tool):
    name = "echo"
    parameters = {"type": "object", "properties": {"value": {"type": "string"}}}
    action_contract = ActionContract(policy=ToolPolicy(when_to_use="读取", when_not_to_use="写入"))

    def execute(self, arguments, *, context):
        self.invocation = context
        return ToolCallResult(output={"text": arguments.get("value", "")})


def test_loading_keeps_module_and_frozen_schema_independent():
    first, second = Echo(), Echo()
    left, right = Tools(), Tools()
    left.load(Provider(first))
    right.load(Provider(second))
    assert first.action_contract is not second.action_contract
    assert first.action_contract.adapter.tool is first
    assert second.action_contract.adapter.tool is second
    left.prepare()
    bound = left.bind(ToolInvocationContext(session_id="s", turn_id="t"))
    original = bound.snapshot.schemas
    original[0]["function"]["parameters"]["properties"]["value"]["type"] = "number"
    assert bound.snapshot.schemas[0]["function"]["parameters"]["properties"]["value"]["type"] == "string"
    left.stop()


def test_basic_execution_uses_trusted_invocation_without_injecting_model_arguments():
    from agent.types.model import ToolCallRequest
    tool, tools = Echo(), Tools()
    tools.load(Provider(tool))
    tools.prepare()
    invocation = ToolInvocationContext(session_id="s", turn_id="t", actor_id="actual-user")
    result = tools.bind(invocation).execute((ToolCallRequest(id="provider", name="echo", arguments={"value": "ok"}),))[0]
    assert result.ok and result.text == "ok"
    assert tool.invocation is invocation
    tools.stop()


def test_loading_after_prepare_and_duplicate_names_are_rejected():
    tools = Tools()
    tools.load(Provider(Echo()))
    with pytest.raises(ValueError, match="重复"):
        tools.load(Provider(Echo()))
    tools.prepare()
    with pytest.raises(RuntimeError, match="装配"):
        tools.load(Provider(Echo()))
    tools.stop()
