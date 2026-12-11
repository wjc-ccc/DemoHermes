"""日常测评独立账本：请求先落库，未知完成状态不自动重发。"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
import time
import uuid


def dumps(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def digest(value):
    return hashlib.sha256(dumps(value).encode()).hexdigest()


def save_json(path, value):
    path = Path(path)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    temporary.replace(path)


from agent.types.eval.daily_memory_store import DailyMemoryStoreConfig
_CONFIG = DailyMemoryStoreConfig()

class DailyStore:
    def __init__(self, path):
        self.path = Path(path)

    @contextmanager
    def db(self):
        connection = sqlite3.connect(self.path, timeout=_CONFIG.dailystore_db_timeout)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.db() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS daily_tasks(
                    task_id TEXT PRIMARY KEY,case_id TEXT NOT NULL,suite TEXT NOT NULL,arm TEXT NOT NULL,
                    step INTEGER NOT NULL,requested_k INTEGER,actual_k INTEGER,status TEXT NOT NULL,
                    answer TEXT,result_json TEXT,reused_from TEXT,created_at REAL NOT NULL,finished_at REAL);
                CREATE TABLE IF NOT EXISTS daily_calls(
                    call_id TEXT PRIMARY KEY,task_id TEXT,case_id TEXT NOT NULL,phase TEXT NOT NULL,
                    provider TEXT,model TEXT,request_json TEXT NOT NULL,response_json TEXT,usage_json TEXT,
                    input_tokens INTEGER,output_tokens INTEGER,status TEXT NOT NULL,error TEXT,
                    started_at REAL NOT NULL,finished_at REAL);
                CREATE INDEX IF NOT EXISTS daily_calls_case ON daily_calls(case_id,phase);
            """)

    def task(self, case_id, suite, arm="default", step=0, requested_k=None):
        identity = f"{case_id}:{suite}:{arm}:{step}"
        with self.db() as db:
            db.execute("INSERT OR IGNORE INTO daily_tasks(task_id,case_id,suite,arm,step,requested_k,status,created_at) "
                       "VALUES(?,?,?,?,?,?,'pending',?)", (identity,case_id,suite,arm,step,requested_k,time.time()))
            row = dict(db.execute("SELECT * FROM daily_tasks WHERE task_id=?", (identity,)).fetchone())
        return row

    def start(self, task):
        with self.db() as db:
            return db.execute("UPDATE daily_tasks SET status='running' WHERE task_id=? AND status='pending'",
                              (task["task_id"],)).rowcount == 1

    def finish(self, task, result, *, answer=None, actual_k=None, reused_from=None, status="completed"):
        with self.db() as db:
            db.execute("UPDATE daily_tasks SET status=?,answer=?,result_json=?,actual_k=?,reused_from=?,finished_at=? "
                       "WHERE task_id=?", (status,answer,dumps(result),actual_k,reused_from,time.time(),task["task_id"]))

    def get(self, task_id):
        with self.db() as db:
            row = db.execute("SELECT * FROM daily_tasks WHERE task_id=?", (task_id,)).fetchone()
            return dict(row) if row else None

    def call_start(self, task, phase, provider, model, request):
        identity = uuid.uuid4().hex
        with self.db() as db:
            db.execute("INSERT INTO daily_calls(call_id,task_id,case_id,phase,provider,model,request_json,status,started_at) "
                       "VALUES(?,?,?,?,?,?,?,'running',?)", (identity,task["task_id"],task["case_id"],phase,
                                                            provider,model,dumps(request),time.time()))
        return identity

    def call_end(self, identity, response=None, usage=None, *, error=None):
        usage = usage or None
        incoming = (usage.get("input_tokens", usage.get("prompt_tokens")) if usage else None)
        outgoing = (usage.get("output_tokens", usage.get("completion_tokens")) if usage else None)
        with self.db() as db:
            db.execute("UPDATE daily_calls SET response_json=?,usage_json=?,input_tokens=?,output_tokens=?,status=?,error=?,finished_at=? WHERE call_id=?",
                       (dumps(response) if response is not None else None,dumps(usage) if usage else None,incoming,outgoing,
                        "failed" if error else "completed",error,time.time(),identity))

    def usage(self):
        with self.db() as db:
            return [dict(row) for row in db.execute("SELECT phase,COUNT(*) calls,SUM(input_tokens) input_tokens,"
                "SUM(output_tokens) output_tokens,SUM(input_tokens IS NULL) missing_input_usage,"
                "SUM(status='failed') failed,SUM(status='running') running FROM daily_calls GROUP BY phase")]


class AuditedModel:
    def __init__(self, delegate, store, task, phase, *, context_tokens=_CONFIG.auditedmodel_context_tokens, max_tool_rounds=None):
        self.delegate, self.store, self.task, self.phase = delegate, store, task, phase
        self.name, self.model_name = delegate.name, delegate.model_name
        self.supports_images = False
        self.max_tool_rounds, self.calls = max_tool_rounds, 0

    def chat(self, messages, tools=None, **options):
        from agent.core.model.call_options import structured_call_options
        self.calls += 1
        if self.max_tool_rounds is not None and self.calls > self.max_tool_rounds:
            tools = None
            options["tool_choice"] = {"type": "none"}
            messages = [*messages,{"role":"user","content":"本轮工具步骤已结束。现在必须直接简短回答当前请求，不再调用任何工具；验收未完成则明确未知，不编造成功。"}]
        options.setdefault("temperature", 0)
        options.setdefault("max_tokens", 4096 if self.phase in {"extraction", "merge"} else 1200)
        for key,value in structured_call_options(self.delegate).items():
            options.setdefault(key,value)
        request = {"messages":messages,"tools":tools,"options":options}
        identity = self.store.call_start(self.task,self.phase,self.name,self.model_name,request)
        try:
            response = self.delegate.chat(messages,tools=tools,**options)
        except Exception as exc:
            self.store.call_end(identity,error=type(exc).__name__)
            raise
        self.store.call_end(identity,response.model_dump(mode="json"),response.usage)
        if self.max_tool_rounds is not None and self.calls > self.max_tool_rounds and response.has_tool_calls:
            raise RuntimeError("模型在终答阶段仍调用工具；已保留原响应，不重抽")
        return response


class AuditedHttp:
    def __init__(self, store, task, phase):
        import httpx
        self.store,self.task,self.phase = store,task,phase
        self.client = httpx.Client()

    def post(self,url,**kwargs):
        payload = kwargs.get("json") or {}
        identity = self.store.call_start(self.task,self.phase,"configured-service",payload.get("model"),
                                         {"url":str(url),"body":payload})
        try:
            response = self.client.post(url,**kwargs)
            body = response.json()
            self.store.call_end(identity,body,body.get("usage"),
                                error=f"http_{response.status_code}" if response.status_code>=400 else None)
            return response
        except Exception as exc:
            self.store.call_end(identity,error=type(exc).__name__)
            raise

    def close(self):
        self.client.close()
