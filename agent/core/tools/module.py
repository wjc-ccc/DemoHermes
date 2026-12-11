"""工具能力模块：显式加载、单份声明、冻结与执行。"""
from __future__ import annotations
from copy import deepcopy
from dataclasses import replace
from types import CodeType
from jsonschema import Draft202012Validator
from agent.types.action.execution import digest
from agent.types.tools import ToolProvider, ToolInvocationContext, ToolSnapshot


class _DeclaredTool:
    """未启用受控执行时保留工具引用，不加载 Action 实现。"""

    def __init__(self, tool):
        self.tool = tool


def strict_schema(schema):
    schema = deepcopy(schema)
    def visit(node):
        if isinstance(node, dict):
            if "$ref" in node and not str(node["$ref"]).startswith("#/"):
                raise ValueError("工具 schema 禁止远程 $ref")
            if node.get("type") == "object" or "properties" in node:
                node["additionalProperties"] = False
            for value in node.values():
                visit(value)
        elif isinstance(node, list):
            for value in node:
                visit(value)
    visit(schema)
    Draft202012Validator.check_schema(schema)
    return schema


class TurnTools:
    """本轮唯一的工具接口；内部状态不跨出执行模块。"""

    def __init__(self, tools, invocation, context=None):
        self._tools, self._invocation, self._context = tools, invocation, context
        self.snapshot = ToolSnapshot(schemas=tuple(tools.get_schemas(context=context)))

    def execute(self, requests):
        return self._tools._execution.execute(requests, self._invocation, self._context)


class Tools:
    def __init__(self, *, trace=None, database=None, action_config=None, policy_config=None):
        if trace is None:
            from agent.core.agent_loop_trace import AgentLoopTrace
            from agent.core.event_bus import EventBus
            from agent.core.perception.perception_trace import PerceptionTrace
            trace = AgentLoopTrace(EventBus(), PerceptionTrace())
        self.trace = trace
        self._entries = {}
        self._database = database
        self._action_config = action_config
        self._policy_config = policy_config
        self.action = None
        self._execution = None
        self._started = False

    def load(self, provider: ToolProvider) -> None:
        if self._execution is not None:
            raise RuntimeError("工具已冻结，不能在装配后加载")
        for tool in provider.get_tools():
            if tool.name in self._entries:
                raise ValueError(f"重复注册工具: {tool.name}")
            strict_schema(tool.parameters)
            contract = getattr(tool, "action_contract", None)
            if self._database is not None and contract is None:
                raise ValueError(f"工具缺少 action 定级: {tool.name}")
            if contract is not None and contract.output_schema is not None:
                Draft202012Validator.check_schema(contract.output_schema)
            if contract is not None:
                adapter = contract.adapter
                if adapter is None and self._database is not None:
                    from agent.core.action.adapters.builtin import BuiltinToolAdapter
                    adapter = BuiltinToolAdapter(tool)
                elif adapter is None:
                    adapter = _DeclaredTool(tool)
                tool.action_contract = replace(contract, operations=dict(contract.operations),
                    output_schema=deepcopy(contract.output_schema), adapter=adapter)
            self._entries[tool.name] = tool

    def prepare(self):
        if self._execution is not None:
            return
        from agent.core.tools.execution import _ExecutionPipeline
        if self._database is not None:
            from agent.core.action.runtime import ActionRuntime
            self.action = ActionRuntime(self._database, self, config=self._action_config,
                trace=self.trace, policy_config=self._policy_config)
            self._execution = self.action._execution
        else:
            self._execution = _ExecutionPipeline(self.trace, catalog=self)

    def start(self):
        self.prepare()
        if not self._started:
            if self.action is not None:
                self.action.recover()
            self._started = True

    def stop(self):
        if self._execution is not None:
            self._execution.stop()
        self._started = False

    def bind(self, invocation: ToolInvocationContext, *, policy=None):
        if self._execution is None:
            raise RuntimeError("工具尚未装配")
        context = self.action.bind_context(invocation, policy=policy) if self.action is not None else None
        return TurnTools(self, invocation, context)

    def get(self, name):
        return self._entries.get(name)

    def list_tools(self):
        return list(self._entries)

    def names(self):
        return tuple(self._entries)

    def get_tools(self):
        return tuple(self._entries.values())

    def get_schemas(self, *, context=None):
        schemas = []
        for name in context.toolset.tools if context is not None else self._entries:
            tool = self._entries[name]
            if context is not None:
                contract = context.contracts[name]
                policy = tool.action_contract.policy
                description = contract["description"] + f"\n何时使用：{policy.when_to_use}\n何时不用：{policy.when_not_to_use}"
                parameters = contract["parameters"]
            else:
                description, parameters = tool.description, tool.parameters
            schemas.append({"type": "function", "function": {"name": name,
                "description": description, "parameters": deepcopy(parameters)}})
        return schemas

    def policy_for(self, name, arguments):
        contract = self._entries[name].action_contract
        return contract.operations.get(arguments.get("operation") or arguments.get("action"), contract.policy)

    def contract(self, name):
        entry = self._entries[name]
        return {
            "name": name, "description": entry.description,
            "parameters": strict_schema(entry.parameters),
            "output_schema": entry.action_contract.output_schema, "policy": entry.action_contract.policy.model_dump(mode="json"),
            "operations": {key: policy.model_dump(mode="json") for key, policy in entry.action_contract.operations.items()},
            "implementation_hash": self._code_hash(entry.execute),
            "pre_guards": [{"version": getattr(guard, "version", "1"), "code_hash": self._code_hash(guard)}
                           for guard in entry.action_contract.pre_guards],
            "post_guards": [{"version": getattr(guard, "version", "1"), "code_hash": self._code_hash(guard)}
                            for guard in entry.action_contract.post_guards],
        }

    @staticmethod
    def _code_hash(function):
        code = getattr(function, "__code__", None)
        def constant(value):
            if isinstance(value, CodeType):
                return {"bytecode": value.co_code.hex(), "names": value.co_names,
                        "constants": tuple(constant(item) for item in value.co_consts)}
            if isinstance(value, (tuple, frozenset)):
                values = [constant(item) for item in value]
                return sorted(values, key=repr) if isinstance(value, frozenset) else values
            return repr(value)
        return digest(constant(code)) if code else None

    def contract_hash(self, name):
        return digest(self.contract(name))

    def validate(self, toolset):
        from agent.core.action.policy import RISK_ORDER
        for name in toolset.tools:
            entry = self.get(name)
            if entry is None:
                raise ValueError(f"工具未注册: {name}")
            policies = (entry.action_contract.policy, *entry.action_contract.operations.values())
            for policy in policies:
                if RISK_ORDER[policy.risk] > RISK_ORDER[toolset.max_risk]:
                    raise ValueError(f"工具风险超出工具集: {name}")
                if toolset.max_calls.get(name, policy.max_calls_per_turn) not in range(1, policy.max_calls_per_turn + 1):
                    raise ValueError(f"工具集不能放宽调用预算: {name}")
                if RISK_ORDER[policy.risk] >= RISK_ORDER["high"] and policy.effect != "read":
                    if not policy.recovery_tool or policy.recovery_tool not in toolset.tools:
                        raise ValueError(f"高风险工具缺少可用 recovery_tool: {name}")
                    recovery = self.policy_for(policy.recovery_tool, {})
                    if recovery.effect != "read":
                        raise ValueError("recovery_tool 必须只读")

