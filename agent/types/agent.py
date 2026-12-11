"""Agent 对网关公开的执行协议，不包含运输和内部阶段状态。"""
from __future__ import annotations

from concurrent.futures import Future
from dataclasses import dataclass
from typing import Callable, Protocol

from agent.types.action.plan import Plan
from agent.types.action.policy import AssemblyPolicy
from agent.types.channel import InboundEvent, SessionSource
from agent.types.conversation import SessionReset, TurnResult


@dataclass(frozen=True)
class AgentStatus:
    agent_id: str = "main"
    sessions: tuple[dict, ...] = ()
    memory: bool = False
    action: bool = False
    storage: str = "sqlite"
    database: str | None = None
    model: str = "unknown"
    tools: tuple[str, ...] = ()
    skills: tuple[str, ...] = ()


EnqueueTurn = Callable[[Callable[[], TurnResult]], Future[TurnResult]]


class AgentProtocol(Protocol):
    agent_id: str

    def run_turn(self, session_key: str, event: InboundEvent, *,
                 policy: AssemblyPolicy | None = None) -> TurnResult: ...

    def reset_session(self, session_key: str, source: SessionSource) -> SessionReset: ...

    def create_plan(self, plan: Plan, source: SessionSource) -> Plan: ...

    def run_plan(self, plan_id: str, source: SessionSource, *,
                 enqueue_turn: EnqueueTurn) -> Plan: ...

    def describe(self) -> AgentStatus: ...
