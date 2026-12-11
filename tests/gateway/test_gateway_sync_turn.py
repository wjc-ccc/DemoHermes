"""Gateway 只在事实提交成功后唤醒 Memory reviewer。"""
from tests.agent_fakes import make_gateway, SnapshotMemory
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.core.channel.channel_cli import CliChannel
from tests.agent_fakes import make_agent
from agent.core.event_bus import EventBus
from agent.core.memory.memory_context_loader import MemoryContextLoader
from agent.types.channel import InboundEvent, SessionSource
from agent.core.gateway.gateway import Gateway
from agent.types.model import ModelResponse
from agent.core.storage.sqlite.session_store import SqliteSessionStore


class _MockModel:
    name = "mock"

    def chat(self, messages, tools=None, **kwargs):
        return ModelResponse(text="ok")


def _event(text: str) -> InboundEvent:
    return InboundEvent(
        text=text,
        source=SessionSource(
            channel="cli", chat_id="local", chat_type="dm", user_id="u1"
        ),
    )


def test_gateway_notifies_reviewer_after_commit(tmp_path):
    observed: list[str] = []
    gateway = make_gateway(
        agent=make_agent(model=_MockModel(), event_bus=EventBus()),
        store=RuntimeStorage.open(tmp_path / "memory.db").sessions,
        memory=SnapshotMemory(MemoryContextLoader(tmp_path / "memory"),
                              on_commit=lambda turn: observed.append(turn.turn_id)),
        workers=1,
    )
    gateway.register_channel(CliChannel())
    gateway.start()
    try:
        reply = gateway.ask(_event("你好"), timeout=10)
    finally:
        gateway.stop()

    assert reply.text == "ok"
    assert observed == [reply.metadata["turn_id"]]
