"""Session / Turn 事实与 Memory review outbox 的 SQLite Store。"""
from __future__ import annotations
import json
import logging
import uuid
from pydantic import ValidationError
from agent.types.context import AdmissionVerdict, Anchor
from agent.types.conversation import SessionReset, Session
from .codec import milliseconds
from .errors import SessionIntegrityError
from .execution_store import (
    TOOL_CALL_COLUMNS, insert_perception, insert_session_facts, insert_turn, load_messages, load_stored_tool_call,
)
from agent.types.storage import ArchivedMessage

logger = logging.getLogger(__name__)
_ANCHOR_SLOTS = ('intent','changes','decisions','next_steps','excluded')
_SESSION_COLUMNS = (
    "session_id", "session_key", "is_current", "scope_key", "organization_id", "tenant_id", "user_id",
    "project_id", "channel", "author_id", "status", "created_at", "updated_at", "last_active_at",
    "last_input_tokens",
)

def _escape_like(text):
    return text.replace('\\','\\\\').replace('%','\\%').replace('_','\\_')

class SqliteSessionArchiveReader:
    def __init__(self, database):
        self.db = database

    def search_message_candidates(self, scope, wanted, limit):
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT m.session_id,m.message_id,m.content_text,m.created_at FROM messages m "
                "JOIN sessions s ON m.session_id=s.session_id WHERE s.scope_key=? "
                "AND py_casefold(m.content_text) LIKE ? ESCAPE '\\' ORDER BY m.created_at DESC LIMIT ?",
                (scope.storage_key,f'%{_escape_like(wanted.casefold())}%',limit)).fetchall()
        return [ArchivedMessage(*r) for r in rows]

class SqliteSessionStore:
    """一个深 Store interface：会话恢复、Turn 原子提交和 outbox 调度。"""

    def __init__(self, database, *, executions, memory_jobs, id_factory=None, review_scheduler=None, card_mutator=None):
        self.db = database
        self._db_path = database.path
        self.executions = executions
        self.memory_jobs = memory_jobs
        self._id_factory = id_factory
        from agent.core.memory.commit import MemoryTurnCommitter
        self._memory_committer = MemoryTurnCommitter(
            jobs=memory_jobs, scheduler=review_scheduler, card_mutator=card_mutator)
        self._action_commit_hook = None

    def attach_memory_committer(self, memory):
        """装配时注入记忆模块，轮次事务不解释记忆卡片或曝光。"""
        self._memory_committer = memory

    def attach_action_commit_hook(self, hook):
        """启动时注入可选事务 hook；本 Store 不导入 action 模块。"""
        self._action_commit_hook = hook

    def _new_session(self, session_key, channel, author_id, scope):
        return Session(session_id=self._id_factory() if self._id_factory else str(uuid.uuid4()),
                       session_key=session_key, channel=channel, author_id=author_id,
                       scope_key=scope.storage_key, organization_id=scope.organization_id,
                       tenant_id=scope.tenant_id, user_id=scope.user_id, project_id=scope.project_id)

    def find(self, session_key):
        with self.db.read() as conn:
            conn.execute('BEGIN')
            row = conn.execute('SELECT session_id FROM sessions WHERE session_key=? AND is_current=1',
                               (session_key,)).fetchone()
            return self._load_session(conn,row[0]) if row else None

    def get_session(self, session_id):
        with self.db.read() as conn:
            conn.execute('BEGIN')
            return self._load_session(conn,session_id)

    def get_or_create(self, session_key, *, scope, channel='', author_id=''):
        with self.db.write() as conn:
            row = conn.execute('SELECT session_id,scope_key FROM sessions WHERE session_key=? AND is_current=1',
                               (session_key,)).fetchone()
            if row:
                if row[1] != scope.storage_key:
                    raise SessionIntegrityError(f'session_key={session_key} 的 scope 与请求 scope 不一致')
                session = self._load_session(conn,row[0])
                if (session.organization_id, session.tenant_id, session.user_id, session.project_id) == (None, None, None, None):
                    conn.execute(
                        'UPDATE sessions SET organization_id=?,tenant_id=?,user_id=?,project_id=? WHERE session_id=?',
                        (scope.organization_id, scope.tenant_id, scope.user_id, scope.project_id, session.session_id))
                    session.organization_id, session.tenant_id = scope.organization_id, scope.tenant_id
                    session.user_id, session.project_id = scope.user_id, scope.project_id
                return session
            session = self._new_session(session_key,channel,author_id,scope)
            self._upsert_session(conn,session,scope)
            return session

    def commit_turn(self, session, turn, *, scope, perception=None):
        """同一事务提交 Session、Turn、事实和待审 outbox。"""
        if turn.session_id != session.session_id:
            raise SessionIntegrityError('Turn 属于其他会话')
        with self.db.write() as conn:
            self._upsert_session(conn,session,scope)
            _save_context(conn,session)
            sequence = insert_turn(conn, turn, scope_key=scope.storage_key)
            insert_perception(conn, turn.turn_id, perception)
            insert_session_facts(conn, session)
            # ACTION-HOOK-06：提交暂存卡片前核验 action 领取凭证；未启用时无 hook。
            # 事务回执与业务修改同时提交，详见 agent/core/action/docs/INTEGRATION.md。
            if self._action_commit_hook is not None:
                self._action_commit_hook.before_commit(conn, session, turn)
            self._memory_committer.apply_turn(conn, session, turn, scope=scope,
                on_mutation=self._action_commit_hook.record_mutation if self._action_commit_hook is not None else None)
            if self._action_commit_hook is not None:
                self._action_commit_hook.finish_turn(conn, session, turn)


    def close_and_reset(self, session_key, session, *, scope, channel='', author_id=''):
        with self.db.write() as conn:
            active = conn.execute('SELECT session_id FROM sessions WHERE session_key=? AND is_current=1',
                                  (session_key,)).fetchone()
            if not active or active[0] != session.session_id:
                raise SessionIntegrityError('被重开的会话已经不是当前会话')
            closed = session.model_copy(update={'status':'completed', 'is_current': False})
            self._upsert_session(conn,closed,scope)
            insert_session_facts(conn,closed)
            new_session = self._new_session(session_key, channel, author_id, scope)
            self._upsert_session(conn,new_session,scope)
            self._memory_committer.on_session_reset(conn, closed, scope=scope)
            return SessionReset(closed_session=closed,new_session=new_session)

    def archive(self, session_id):
        with self.db.write() as conn:
            if conn.execute('SELECT 1 FROM sessions WHERE session_id=?', (session_id,)).fetchone() is None:
                return False
            conn.execute('UPDATE sessions SET is_current=0,status=?,updated_at=? WHERE session_id=?',
                         ('completed', milliseconds(), session_id))
            return True

    def diagnostics(self):
        # 此方法检查写连接配置，不执行迁移或写入数据。
        from .database import connect
        conn = connect(self._db_path)
        try:
            return dict(journal_mode=conn.execute('PRAGMA journal_mode').fetchone()[0],
                        foreign_keys=bool(conn.execute('PRAGMA foreign_keys').fetchone()[0]),
                        busy_timeout=conn.execute('PRAGMA busy_timeout').fetchone()[0],
                        schema_versions=tuple(r[0] for r in conn.execute('SELECT version FROM schema_migrations ORDER BY version')))
        finally:
            conn.close()

    def list_sessions(self):
        with self.db.read() as conn:
            rows = conn.execute('SELECT s.session_key,s.session_id,s.channel,s.author_id,s.last_active_at,'
                '(SELECT COUNT(*) FROM messages m WHERE m.session_id=s.session_id) FROM sessions s '
                'WHERE s.is_current=1 ORDER BY s.last_active_at DESC').fetchall()
        return [dict(session_key=r[0],session_id=r[1],channel=r[2],author_id=r[3] or '',
                     last_active_at=r[4],message_count=r[5]) for r in rows]

    def list_debug_sessions(self, *, scope_key=None, limit=None):
        """Return active and archived sessions for the read-only debug UI."""
        limit = self.db.config.debug_session_default_limit if limit is None else limit
        where = 'WHERE s.scope_key=?' if scope_key else ''
        args = (scope_key,) if scope_key else ()
        with self.db.read() as conn:
            rows = conn.execute('SELECT s.session_id,s.session_key,s.status,s.channel,s.author_id,'
                's.created_at,s.updated_at,s.last_active_at,'
                '(SELECT COUNT(*) FROM turns t WHERE t.session_id=s.session_id),'
                '(SELECT COUNT(*) FROM messages m WHERE m.session_id=s.session_id) FROM sessions s '+where+
                ' ORDER BY s.last_active_at DESC,s.session_id DESC LIMIT ?',(*args,min(self.db.config.debug_session_limit,max(1,limit)))).fetchall()
        return [dict(session_id=r[0],session_key=r[1],status=r[2],channel=r[3],author_id=r[4] or '',
                     created_at=r[5],updated_at=r[6],last_active_at=r[7],
                     turn_count=r[8],message_count=r[9]) for r in rows]

    @staticmethod
    def _upsert_session(conn, session, scope):
        previous = conn.execute('SELECT scope_key,session_key FROM sessions WHERE session_id=?',
                                (session.session_id,)).fetchone()
        if previous and previous != (scope.storage_key,session.session_key):
            raise SessionIntegrityError('已有 Session 的 scope 或 route 不可更改')
        conn.execute(
            'INSERT INTO sessions (session_id,session_key,is_current,scope_key,organization_id,tenant_id,user_id,'
            'project_id,channel,author_id,status,created_at,updated_at,last_active_at,last_input_tokens) '
            'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET '
            'is_current=excluded.is_current,channel=excluded.channel,author_id=excluded.author_id,'
            'status=excluded.status,updated_at=excluded.updated_at,last_active_at=excluded.last_active_at,'
            'last_input_tokens=excluded.last_input_tokens,'
            'organization_id=coalesce(sessions.organization_id,excluded.organization_id),'
            'tenant_id=coalesce(sessions.tenant_id,excluded.tenant_id),'
            'user_id=coalesce(sessions.user_id,excluded.user_id),'
            'project_id=coalesce(sessions.project_id,excluded.project_id)',
            (session.session_id, session.session_key, int(session.is_current), scope.storage_key,
             scope.organization_id, scope.tenant_id, scope.user_id, scope.project_id,
             session.channel, session.author_id, session.status, session.created_at, session.updated_at,
             session.last_active_at, session.last_input_tokens))

    @staticmethod
    def _load_session(conn, session_id):
        row = conn.execute(
            f'SELECT {",".join(_SESSION_COLUMNS)} FROM sessions WHERE session_id=?', (session_id,)
        ).fetchone()
        if row is None:
            return None
        data = dict(zip(_SESSION_COLUMNS, row))
        data['is_current'] = bool(data['is_current'])
        columns = ",".join(TOOL_CALL_COLUMNS)
        tool_calls = [load_stored_tool_call(item) for item in conn.execute(
            f'SELECT {columns} FROM tool_calls WHERE session_id=? ORDER BY created_at,tool_call_id', (session_id,))]
        return Session(**data, messages=load_messages(conn, session_id=session_id), tool_calls=tool_calls,
                       context_anchor=_load_anchor(conn, session_id), context_verdicts=_load_verdicts(conn, session_id))


def apply_persisted_context(conn, session):
    """把 Anchor 和定案从各自的表填回内存会话。表不存在或没有行时保持原值。"""
    anchor = _load_anchor(conn, session.session_id)
    if anchor is not None:
        session.context_anchor = anchor
    verdicts = _load_verdicts(conn, session.session_id)
    if verdicts:
        session.context_verdicts = verdicts


def _save_context(conn, session):
    anchor = session.context_anchor
    if isinstance(anchor, dict):
        try:
            anchor = Anchor.model_validate(anchor)
        except (TypeError, ValueError, ValidationError):
            anchor = False
    if isinstance(anchor, Anchor):
        dumped = anchor.model_dump(mode='json')
        conn.execute(
            'INSERT INTO session_anchors (session_id,anchor_id,version,covered_start_seq,covered_end_seq,'
            'covered_start_message_id,covered_end_message_id,covered_turn_count,source_digest,facts_json) '
            'VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET '
            'anchor_id=excluded.anchor_id,version=excluded.version,'
            'covered_start_seq=excluded.covered_start_seq,covered_end_seq=excluded.covered_end_seq,'
            'covered_start_message_id=excluded.covered_start_message_id,'
            'covered_end_message_id=excluded.covered_end_message_id,'
            'covered_turn_count=excluded.covered_turn_count,source_digest=excluded.source_digest,'
            'facts_json=excluded.facts_json',
            (session.session_id, anchor.anchor_id, anchor.version, anchor.covered_start_seq,
             anchor.covered_end_seq, anchor.covered_start_message_id, anchor.covered_end_message_id,
             anchor.covered_turn_count, anchor.source_digest,
             json.dumps({slot: dumped[slot] for slot in _ANCHOR_SLOTS}, ensure_ascii=False)))
    elif anchor is None:
        conn.execute('DELETE FROM session_anchors WHERE session_id=?', (session.session_id,))
    conn.execute('DELETE FROM admission_verdicts WHERE session_id=?', (session.session_id,))
    rows = []
    for key, verdict in session.context_verdicts.items():
        if not isinstance(verdict, AdmissionVerdict):
            try:
                verdict = AdmissionVerdict.model_validate(verdict)
            except (TypeError, ValueError, ValidationError):
                continue
        if verdict.message_id != key:
            continue
        rows.append((session.session_id, verdict.message_id, verdict.tool_call_id, verdict.action,
                     verdict.score, verdict.source, verdict.reason, verdict.kind, verdict.still_needed,
                     int(verdict.missed)))
    if rows:
        conn.executemany(
            'INSERT INTO admission_verdicts (session_id,message_id,tool_call_id,action,score,source,'
            'reason,kind,still_needed,missed) VALUES (?,?,?,?,?,?,?,?,?,?)', rows)


def _load_anchor(conn, session_id):
    row = conn.execute(
        'SELECT anchor_id,version,covered_start_seq,covered_end_seq,covered_start_message_id,'
        'covered_end_message_id,covered_turn_count,source_digest,facts_json '
        'FROM session_anchors WHERE session_id=?', (session_id,)).fetchone()
    if row is None:
        return None
    return dict(anchor_id=row[0], version=row[1], session_id=session_id, covered_start_seq=row[2],
                covered_end_seq=row[3], covered_start_message_id=row[4], covered_end_message_id=row[5],
                covered_turn_count=row[6], source_digest=row[7], **json.loads(row[8]))


def _load_verdicts(conn, session_id):
    rows = conn.execute(
        'SELECT message_id,tool_call_id,action,score,source,reason,kind,still_needed,missed '
        'FROM admission_verdicts WHERE session_id=?', (session_id,)).fetchall()
    return {row[0]: dict(message_id=row[0], tool_call_id=row[1], action=row[2], score=row[3], source=row[4],
                         reason=row[5], kind=row[6], still_needed=row[7], missed=bool(row[8])) for row in rows}
