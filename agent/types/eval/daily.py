"""日常记忆测评的冻结数据协议；运行期状态不混入题目金标。"""
from __future__ import annotations

from typing import Any, Literal, TypedDict


DailyCaseKind = Literal["requirement", "correction", "positive", "negative", "transient"]


class DailyFact(TypedDict):
    id: str
    text: str
    alternatives: list[str]


class DailyCase(TypedDict):
    case_id: str
    scenario_id: str
    category: str
    title: str
    kind: DailyCaseKind
    project: str
    turns: list[str]
    question: str
    required_facts: list[DailyFact]
    forbidden_claims: list[DailyFact]
    world: dict[str, Any]
    oracle: dict[str, Any]
    content_hash: str
