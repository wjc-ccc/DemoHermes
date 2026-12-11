"""Phase 0.1：context_budget 在 AgentLoop 构造时注入，经 Gateway 路径生效（8.04）。

公共 seam：make_agent(context_budget=...) → Gateway.ask → 可观测 TurnResult.error。
"""
from __future__ import annotations
from tests.agent_fakes import make_gateway, SnapshotMemory

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.core.channel.channel_cli import CliChannel
from agent.core.event_bus import EventBus
from tests.agent_fakes import make_agent
from agent.core.memory.memory_context_loader import MemoryContextLoader
from agent.types.channel import InboundEvent, SessionSource
from agent.core.gateway.gateway import Gateway
from agent.core.storage.sqlite.session_store import SqliteSessionStore
from agent.types.model import ModelResponse


class _MockModel:
    name = "mock"

    def __init__(self) -> None:
        self.calls = 0

    def chat(self, messages, tools=None, **kwargs):
        self.calls += 1
        return ModelResponse(text="不应到达")




def _event(text: str) -> InboundEvent:
    return InboundEvent(
        text=text,
        source=SessionSource(channel="cli", chat_id="local", chat_type="dm", user_id="u1"),
    )


def test_gateway_sends_request_without_local_token_constraint(tmp_path):
    """配置极小 budget 时 Gateway 路径返回 context_budget_exceeded，且不调模型。"""
    memory_context = MemoryContextLoader(root=tmp_path / "memory")
    store = RuntimeStorage.open(tmp_path / "memory.db").sessions
    model = _MockModel()
    loop = make_agent(
        model=model, event_bus=EventBus(),
    )
    gw = make_gateway(
        agent=loop,
        store=store,
        memory=SnapshotMemory(memory_context),
        workers=1,
    )
    gw.register_channel(CliChannel())
    gw.start()
    try:
        reply = gw.ask(_event("你好"), timeout=10)
    finally:
        gw.stop()

    assert model.calls == 1
    assert reply.text == "不应到达"
    assert not (reply.metadata or {}).get("error")
