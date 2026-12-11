"""评测专用装配：正式 Agent 入口，显式工具与冻结记忆。"""
from __future__ import annotations
import json
from pathlib import Path
from agent.core.memory.memory import Memory
from agent.core.agent import Agent
from agent.types.channel import InboundEvent, SessionSource


class EvaluationTools:
    def __init__(self, *tools):
        self._tools = tuple(tools)

    def get_tools(self):
        return self._tools


class _NoExtractionModel:
    def get(self):
        raise RuntimeError("评测冻结上下文不启动提炼模型")


class FrozenEvaluationMemory(Memory):
    """只替换评测选定的上下文，曝光及事务写入继续使用 Memory 实现。"""
    def __init__(self, storage, snapshot):
        super().__init__(storage, _NoExtractionModel(), root=storage.db.path.parent / "memory",
                         project_root=storage.db.path.parent)
        self._snapshot = snapshot

    def freeze(self, scope, *, session_id, query="", persist=True):
        if self._snapshot is None:
            return super().freeze(scope, session_id=session_id, query=query, persist=persist)
        if self._snapshot.scope != scope or self._snapshot.session_id != session_id:
            raise ValueError("评测快照不属于本轮会话")
        return self._snapshot


class EvaluationAgent(Agent):
    """实验数据的可信身份来自固定作用域，生产渠道映射保持原样。"""
    def __init__(self, *args, evaluation_scope, **kwargs):
        super().__init__(*args, **kwargs)
        self._evaluation_scope = evaluation_scope

    def _session_for(self, session_key, source):
        scope = self._evaluation_scope
        session = self.store.get_or_create(session_key, scope=scope, channel=source.channel,
                                           author_id=scope.user_id or source.user_id or "")
        return session, scope


def evaluation_source(scope):
    return SessionSource(channel=scope.tenant_id or "evaluation", user_id=scope.user_id)


def run_evaluation_turn(agent, session, scope, text, *, ephemeral_prompt=None):
    result = agent.run_turn(session.session_key, InboundEvent(text=text,
        source=evaluation_source(scope), ephemeral_prompt=ephemeral_prompt))
    if result.persistence_error:
        raise RuntimeError("评测轮次提交失败：" + result.persistence_error)
    return result


class EvaluationSessionRepository:
    """黄金历史实验保存完整轮次，历史种子不冒充真实生产会话。"""
    def __init__(self, store, task_id, session):
        self.db = type("EvaluationDatabase", (), {"path": Path(store.path)})()
        self._store, self._task_id, self.session = store, task_id, session
        with store.db() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS eval_agent_turns ("
                "task_id TEXT NOT NULL,turn_id TEXT NOT NULL,session_json TEXT NOT NULL,"
                "turn_json TEXT NOT NULL,perception_json TEXT,PRIMARY KEY(task_id,turn_id))")

    def get_or_create(self, key, *, scope, channel="", author_id=""):
        if self.session.session_key != key:
            raise ValueError("评测会话身份不匹配")
        self.session.channel, self.session.author_id = channel, author_id
        return self.session

    def commit_turn(self, session, turn, *, scope, perception=None):
        if session is not self.session or turn.session_id != session.session_id:
            raise ValueError("评测轮次不属于当前会话")
        with self._store.db() as conn:
            conn.execute("INSERT INTO eval_agent_turns VALUES (?,?,?,?,?)", (self._task_id,turn.turn_id,
                session.model_dump_json(),turn.model_dump_json(),
                perception.model_dump_json() if perception is not None else None))

    def list_sessions(self):
        return [{"session_id": self.session.session_id, "session_key": self.session.session_key}]
