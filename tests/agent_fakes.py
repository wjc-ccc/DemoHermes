"""离线测试装配：只经过 Agent 的真实业务入口，不恢复旧 Loop 接口。"""
from __future__ import annotations

from pathlib import Path
from threading import RLock
from types import SimpleNamespace

from agent.core.agent import Agent
from agent.core.agent_loop_trace import AgentLoopTrace
from agent.core.event_bus import EventBus
from agent.core.gateway.session_key import build_session_key
from agent.core.memory.memory_scope import build_memory_scope
from agent.core.perception.perception_anchor import ModelAnchorBuilder
from agent.core.perception.perception_engine import PerceptionBuilder
from agent.core.perception.perception_trace import PerceptionTrace
from agent.core.tools.module import Tools
from agent.types.agent_loop import LoopConfig
from agent.types.channel import InboundEvent, SessionSource
from agent.types.conversation import ContentPart, Session, SessionReset
from agent.types.perception.admission import AdmissionPolicy
from agent.types.perception.engine import PerceptionConfig
from agent.types.tools import ToolInvocationContext


class ToolSet:
    """测试直接声明提供哪些工具；生产加载仍使用 ToolProvider。"""

    def __init__(self, *definitions):
        self._definitions = {tool.name: tool for tool in definitions}

    def register(self, tool):
        if tool.name in self._definitions:
            raise ValueError("重复工具")
        self._definitions[tool.name] = tool

    def get_tools(self):
        return tuple(self._definitions.values())

    def get(self, name):
        return self._definitions.get(name)

    def get_schemas(self):
        return [tool.to_openai_schema() for tool in self._definitions.values()]

    def list_tools(self):
        return list(self._definitions)


class SessionRepository:
    """可控的会话仓库；保留传入对象供上下文、并发与失败事实断言使用。"""

    def __init__(self):
        self.db = SimpleNamespace(path=Path("test-agent.db"))
        self._sessions = {}
        self._lock = RLock()
        self.turns = []

    def seed(self, key, session, source):
        session.session_key = key
        session.channel = source.channel
        session.author_id = source.user_id or ""
        with self._lock:
            self._sessions[key] = session

    def get_or_create(self, key, *, scope, channel="", author_id=""):
        with self._lock:
            if key not in self._sessions:
                self._sessions[key] = Session(session_key=key, channel=channel,
                                               author_id=author_id, scope_key=scope.storage_key)
            return self._sessions[key]

    def commit_turn(self, session, turn, *, scope, perception=None):
        with self._lock:
            self.turns.append(turn)
        return SimpleNamespace(persisted=True)

    def list_sessions(self):
        with self._lock:
            return [dict(session_id=session.session_id, session_key=key,
                         message_count=session.message_count, channel=session.channel,
                         author_id=session.author_id, last_active_at=session.last_active_at)
                    for key, session in self._sessions.items()]

    def find(self, key):
        return self._sessions.get(key)

    def get_session(self, session_id):
        return next((session for session in self._sessions.values() if session.session_id == session_id), None)

    def close_and_reset(self, key, session, *, scope, channel="", author_id=""):
        session.status = "completed"
        replacement = Session(session_key=key, channel=channel, author_id=author_id)
        with self._lock:
            self._sessions[key] = replacement
        return SessionReset(closed_session=session, new_session=replacement)


class SnapshotMemory:
    """仅替换测试上下文输入；曝光持久化另由 Memory 的真实模块测试覆盖。"""

    def __init__(self, loader=None, *, on_commit=None):
        self.snapshots = {}
        self.loader = loader
        self.on_commit = on_commit

    def freeze(self, scope, *, session_id, query="", persist=True):
        if self.loader is not None:
            return self.loader.freeze(scope, session_id=session_id, query=query, persist=persist)
        return self.snapshots.get(session_id)

    def activity(self, scope, *, running):
        pass

    def record_exposure(self, *args, **kwargs):
        pass

    def model_key(self, model):
        return "test-model"

    def after_commit(self, turn):
        if self.on_commit is not None:
            self.on_commit(turn)

    def on_session_end(self, session):
        pass


def make_agent(model=None, *, tools=None, skills=None, event_bus=None,
               perception_trace=None, anchor_builder=None, anchor_model=None,
               action=None, context_judge=None, admission_policy=None, perception_config=None,
               max_iterations=8, model_retries=2, agent_id="main", models=None, model_name=None,
               store=None, memory=None):
    if model is None:
        if models is None:
            from agent.core.model.registry import ModelRegistry
            models = ModelRegistry.default()
        model = models.get(model_name)
    events = event_bus if event_bus is not None else EventBus()
    perception_trace = perception_trace if perception_trace is not None else PerceptionTrace()
    trace = AgentLoopTrace(events, perception_trace)
    if isinstance(tools, Tools):
        execution = tools
    elif getattr(action, "catalog", None) is not None:
        execution = action.catalog
    else:
        execution = Tools(trace=trace)
        if tools is not None:
            execution.load(tools)
        execution.prepare()
    policy = admission_policy or AdmissionPolicy()
    perception = PerceptionBuilder(
        trace=perception_trace,
        anchor_builder=anchor_builder if anchor_builder is not None else ModelAnchorBuilder(anchor_model or model),
        context_judge=context_judge,
        admission_policy=policy.model_copy(update={"readback": execution.get("memory_read") is not None}),
        config=perception_config or PerceptionConfig(), events=events,
    )
    return Agent(model, perception=perception, tools=execution, skills=skills, trace=trace,
                 store=store if store is not None else SessionRepository(), action=action,
                 memory=memory, config=LoopConfig(max_iterations=max_iterations,
                                                model_retries=model_retries, agent_id=agent_id))


def run_agent_turn(agent, session, message, *, memory_snapshot=None, memory_scope=None,
                   ephemeral_prompt=None, assembly_policy=None, memory_trace=None):
    """用测试源构造真实入站，seed 会话后验证完整 run_turn 而非私有迭代。"""
    scope = memory_scope or (memory_snapshot.scope if memory_snapshot is not None else None)
    source = SessionSource(channel=(scope.tenant_id if scope is not None and scope.tenant_id else session.channel or "cli"),
                           chat_id=session.session_id,
                           user_id=(scope.user_id if scope is not None and scope.user_id else session.author_id or "local"))
    key = session.session_key or build_session_key(source, agent_id=agent.agent_id)
    if isinstance(agent.store, SessionRepository):
        agent.store.seed(key, session, source)
    if memory_snapshot is not None:
        if agent.memory is None:
            agent.memory = SnapshotMemory()
        agent.memory.snapshots[session.session_id] = memory_snapshot
    result = agent.run_turn(key, InboundEvent(text=message.content_text, source=source,
                                             content=[ContentPart(**part.model_dump()) for part in message.attachments],
                                             ephemeral_prompt=ephemeral_prompt), policy=assembly_policy)
    actual = next((item for item in session.messages if item.turn_id == result.turn_id and item.role == "user"), None)
    if actual is not None:
        for name in type(message).model_fields:
            setattr(message, name, getattr(actual, name))
    return result


def make_gateway(agent=None, *, model=None, store=None, memory=None, **options):
    """只做测试装配：Gateway 接收真实 Agent，不再接受旧 Loop 参数。"""
    from agent.core.gateway.gateway import Gateway
    from agent.types.model import ModelResponse
    if agent is None:
        model = model or SimpleNamespace(name="test", chat=lambda *args, **kwargs: ModelResponse(text="ok"))
        agent = make_agent(model=model, store=store, memory=memory)
    else:
        if store is not None:
            agent.store = store
        if memory is not None:
            agent.memory = memory
    options.setdefault("event_bus", agent.trace.events)
    return Gateway(agent=agent, **options)


def action_turn(runtime, session, message, *, turn_id, session_key="", memory_scope=None,
                assembly_policy=None, agent_id="main"):
    return runtime.bind_context(ToolInvocationContext(
        session_id=session.session_id, actor_id=session.author_id, channel=session.channel,
        session_key=session_key, turn_id=turn_id, source_message_id=message.message_id,
        memory_scope=memory_scope, agent_id=agent_id,
    ), policy=assembly_policy)
