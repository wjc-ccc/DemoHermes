"""Calculator operation policy. AST execution never evaluates arbitrary Python."""
from agent.types.config import PolicyConfig


class CalculatorConfig(PolicyConfig):
    binary_operators: frozenset[str] = frozenset(("Add", "Sub", "Mult", "Div", "FloorDiv", "Mod", "Pow"))
    unary_operators: frozenset[str] = frozenset(("UAdd", "USub"))
    functions: frozenset[str] = frozenset(("abs", "round", "min", "max", "sqrt"))
