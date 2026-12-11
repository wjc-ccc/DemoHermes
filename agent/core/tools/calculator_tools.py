"""
CalculatorTool — 四则运算计算器（测试用工具）

用于验证「LLM 发起工具调用 → Registry 分发 → 结果回注」完整链路。
出于安全考虑不用 eval：用 ast 解析表达式，只放行白名单节点
（数字、加减乘除、取整、取余、幂、括号、abs/round/min/max/sqrt）。
"""
from __future__ import annotations

from agent.types.calculator_tools import CalculatorConfig
import ast
import math
import operator

from agent.core.tools.base import Tool
from agent.types.builtin_tools import CalculatorToolPolicy
from agent.types.tools import ToolCallResult, ToolInvocationContext, tool_output

# 允许的二元运算符
_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}

# 允许的一元运算符
_UNARY_OPS = {ast.UAdd: operator.pos, ast.USub: operator.neg}

# 允许的白名单函数
_FUNCS = {
    "abs": abs,
    "round": round,
    "min": min,
    "max": max,
    "sqrt": math.sqrt,
}


def _safe_eval(node: ast.AST, config: CalculatorConfig | None = None) -> float:
    """递归求值 AST；遇到白名单外的节点直接抛 ValueError。"""
    config = config or CalculatorConfig()
    if isinstance(node, ast.Expression):
        return _safe_eval(node.body, config)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (int, float)):
            return node.value
        raise ValueError(f"不支持的常量: {node.value!r}")
    if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS and type(node.op).__name__ in config.binary_operators:
        return _BIN_OPS[type(node.op)](_safe_eval(node.left, config), _safe_eval(node.right, config))
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS and type(node.op).__name__ in config.unary_operators:
        return _UNARY_OPS[type(node.op)](_safe_eval(node.operand, config))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _FUNCS and node.func.id in config.functions:
        args = [_safe_eval(a, config) for a in node.args]
        return _FUNCS[node.func.id](*args)
    raise ValueError(f"表达式包含不允许的内容: {ast.dump(node)}")


class CalculatorTool(Tool):
    name = "calculator"
    description = (
        "计算数学表达式的值。支持 + - * / // % ** 、括号以及 "
        "abs/round/min/max/sqrt 函数。需要精确计算时务必调用本工具，不要口算。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "expression": {
                "type": "string",
                "description": "要计算的数学表达式，例如 (3+5)*2 或 sqrt(16)+2**3",
            }
        },
        "required": ["expression"],
    }
    action_contract = CalculatorToolPolicy.action_contract

    def __init__(self, *, config: CalculatorConfig | None = None):
        self.config = config or CalculatorConfig()

    def execute(self, arguments: dict, *, context: ToolInvocationContext) -> ToolCallResult:
        expression = str(arguments.get("expression", "")).strip()
        if not expression:
            return ToolCallResult(ok=False, error="缺少参数 expression")
        try:
            value = _safe_eval(ast.parse(expression, mode="eval"), self.config)
        except Exception as e:
            return ToolCallResult(ok=False, error=f"表达式无法计算: {e}")
        # 整数结果去掉 .0，阅读更友好
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        return ToolCallResult(ok=True, output=tool_output(
            f"{expression} = {value}", expression=expression, value=value,
        ))
