"""黄金题库的单轮配对评测：正式循环、真实准入、逐题保存和盲评。"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import time
import uuid
import zlib
from contextlib import contextmanager
from pathlib import Path

from agent.core import provider
from agent.core.agent import Agent
from agent.core.agent_loop_trace import AgentLoopTrace
from agent.types.agent_loop import LoopConfig
from agent.core.event_bus import EventBus
from agent.core.model.doubao import DoubaoModel
from agent.core.perception.perception_anchor import ModelAnchorBuilder
from agent.core.perception.perception_engine import PerceptionBuilder
from agent.core.perception.perception_judge import SystemOneContextJudge
from agent.core.perception.perception_trace import PerceptionTrace
from agent.core.tools.base import Tool
from agent.core.tools.module import Tools
from scripts.evaluation_agent import EvaluationTools, EvaluationSessionRepository, run_evaluation_turn
from agent.types.memory.scope import IdentityScope
from agent.types.conversation import Message, Session, ToolCall
from agent.types.perception.admission import AdmissionPolicy
from agent.types.perception.anchor import AnchorConfig
from agent.types.perception.engine import PerceptionConfig
from agent.types.perception.trace import normalized_usage
from agent.types.tools import ToolCallResult, tool_output

ROOT = Path(__file__).resolve().parents[1]
DATABASE = ROOT / 'data/evals/complex-300k-v2-final-answer.db'
SCORER_VERSION = 'atomic-semantic-v2'
from agent.types.eval.golden_eval import GoldenEvalConfig
_CONFIG = GoldenEvalConfig()

GRADE_PROMPT = _CONFIG.grade_prompt
EPHEMERAL = _CONFIG.ephemeral


def dumps(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def digest(value):
    return hashlib.sha256(dumps(value).encode()).hexdigest()


def pack(value):
    return zlib.compress(dumps(value).encode(), level=6)


def unpack(value):
    return json.loads(zlib.decompress(value))


def is_quota(error):
    return bool(re.search(r'quota|insufficient|余额|额度|rate.limit|http.?429|失败 429|http.?402|失败 402', str(error), re.I))


def safe_error(error):
    text = str(error)
    for key in (provider.JEVMODEL_API_KEY, provider.DOUBAO_API_KEY, provider.DEEPSEEK_API_KEY, provider.ANTHROPIC_API_KEY):
        if key:
            text = text.replace(key, '[REDACTED]')
    return text[:1500]


class EvalStore:
    def __init__(self, path=DATABASE):
        self.path = Path(path)

    @contextmanager
    def db(self):
        connection = sqlite3.connect(self.path, timeout=_CONFIG.evalstore_db_timeout)
        connection.row_factory = sqlite3.Row
        connection.execute('PRAGMA foreign_keys=ON')
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def initialize(self):
        with self.db() as db:
            db.executescript('''
            CREATE TABLE IF NOT EXISTS eval_runs(
              run_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, config_json TEXT NOT NULL,
              status TEXT NOT NULL, stop_reason TEXT, created_at REAL NOT NULL, finished_at REAL);
            CREATE TABLE IF NOT EXISTS eval_tasks(
              task_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES eval_runs,
              question_id TEXT NOT NULL REFERENCES questions, raw_hash TEXT NOT NULL REFERENCES raw_versions,
              variant TEXT NOT NULL, condition TEXT NOT NULL, status TEXT NOT NULL,
              answer TEXT, result_json TEXT, error TEXT, started_at REAL, finished_at REAL,
              UNIQUE(run_id,question_id,variant,condition));
            CREATE TABLE IF NOT EXISTS eval_calls(
              call_id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES eval_tasks,
              purpose TEXT NOT NULL, provider TEXT, model TEXT, request_z BLOB NOT NULL,
              response_json TEXT, usage_json TEXT, input_tokens INTEGER, output_tokens INTEGER,
              status TEXT NOT NULL, error TEXT, started_at REAL NOT NULL, finished_at REAL);
            CREATE TABLE IF NOT EXISTS eval_builds(
              task_id TEXT NOT NULL REFERENCES eval_tasks, iteration INTEGER NOT NULL,
              messages_z BLOB NOT NULL, metrics_json TEXT NOT NULL, records_json TEXT NOT NULL,
              anchor_json TEXT, PRIMARY KEY(task_id,iteration));
            CREATE TABLE IF NOT EXISTS eval_jev_decisions(
              task_id TEXT NOT NULL REFERENCES eval_tasks, iteration INTEGER NOT NULL,
              message_id TEXT NOT NULL, verdict_json TEXT NOT NULL,
              PRIMARY KEY(task_id,iteration,message_id));
            CREATE TABLE IF NOT EXISTS eval_scores(
              task_id TEXT NOT NULL REFERENCES eval_tasks, version TEXT NOT NULL,
              status TEXT NOT NULL, correct INTEGER, rule_json TEXT NOT NULL,
              semantic_json TEXT, created_at REAL NOT NULL, PRIMARY KEY(task_id,version));
            CREATE TABLE IF NOT EXISTS eval_events(
              event_id INTEGER PRIMARY KEY, task_id TEXT NOT NULL REFERENCES eval_tasks,
              type TEXT NOT NULL, data_json TEXT NOT NULL, created_at REAL NOT NULL);
            ''')

    def call_start(self, task_id, purpose, model, request):
        call_id = uuid.uuid4().hex
        with self.db() as db:
            db.execute('INSERT INTO eval_calls(call_id,task_id,purpose,provider,model,request_z,status,started_at) VALUES(?,?,?,?,?,?,?,?)',
                       (call_id, task_id, purpose, model.name, model.model_name, pack(request), 'running', time.time()))
        return call_id

    def call_end(self, call_id, response=None, error=None):
        raw = getattr(response, 'raw', None) if response is not None else None
        if response is not None and raw is None:
            raw = response.model_dump(mode='json')
        usage = getattr(response, 'usage', None) if response is not None else None
        incoming, outgoing = normalized_usage(usage or {})
        with self.db() as db:
            db.execute('UPDATE eval_calls SET response_json=?,usage_json=?,input_tokens=?,output_tokens=?,status=?,error=?,finished_at=? WHERE call_id=?',
                       (dumps(raw) if raw is not None else None, dumps(usage) if usage else None,
                        incoming, outgoing, 'failed' if error else 'completed', safe_error(error) if error else None, time.time(), call_id))

    def save_answer(self, task_id, result):
        with self.db() as db:
            db.execute('UPDATE eval_tasks SET answer=?,result_json=?,error=?,status=?,finished_at=? WHERE task_id=?',
                       (result.final_text, dumps(result.model_dump(mode='json')), result.error,
                        'answered' if result.completed else 'failed', time.time(), task_id))

    def save_score(self, task_id, status, correct, rules, semantic=None):
        with self.db() as db:
            # 已知评分不覆盖；未知评分可在明确续跑时另留调用记录后补齐。
            db.execute('''INSERT INTO eval_scores VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(task_id,version) DO UPDATE SET status=excluded.status,correct=excluded.correct,
                rule_json=excluded.rule_json,semantic_json=excluded.semantic_json,created_at=excluded.created_at
                WHERE eval_scores.status='unknown' ''',
                       (task_id, SCORER_VERSION, status, correct, dumps(rules), dumps(semantic) if semantic is not None else None, time.time()))

    def event(self, task_id, kind, data):
        with self.db() as db:
            db.execute('INSERT INTO eval_events(task_id,type,data_json,created_at) VALUES(?,?,?,?)', (task_id, kind, dumps(data), time.time()))




def load_case(store, task):
    with store.db() as db:
        question = json.loads(db.execute('SELECT question_json FROM questions WHERE question_id=?', (task['question_id'],)).fetchone()[0])
        checkpoint = db.execute('SELECT * FROM checkpoints WHERE raw_hash=? AND checkpoint_id=?',
                                (task['raw_hash'], question['checkpoint_id'])).fetchone()
        rows = [json.loads(r[0]) for r in db.execute('SELECT message_json FROM messages WHERE raw_hash=? AND seq<=? ORDER BY seq',
                                                    (task['raw_hash'], checkpoint['end_seq']))]
    return question, json.loads(checkpoint['checkpoint_json']), rows


def make_session(rows, task_id):
    session = Session(session_id=task_id, session_key='golden:' + task_id, channel='mock-eval')
    calls = {}
    for raw in rows:
        for call in raw.get('tool_calls') or []:
            calls[call['id']] = (call, raw['turn_id'])
        if raw['role'] == 'tool':
            cid = raw['tool_call_id']
            fn, turn_id = calls[cid]
            failed = bool(raw.get('is_error'))
            args = fn.get('arguments') or {}
            session.tool_calls.append(ToolCall(tool_call_id=cid, provider_tool_call_id=cid,
                session_id=task_id, turn_id=turn_id, tool_name=fn['name'], arguments_json=args,
                status='error' if failed else 'success', result_json={'text': raw['content']},
                error_text=raw['content'] if failed else None))
        content = raw['content']
        if raw.get('is_error') and not content.startswith('工具执行失败'):
            # 与正式 build_tool_message 的错误投影相同；数据库原文不修改。
            content = '工具执行失败: ' + content
        session.add_message(Message(message_id=raw['message_id'], role=raw['role'], content_text=content,
            turn_id=raw['turn_id'], tool_call_id=raw.get('tool_call_id') if raw['role'] == 'tool' else None))
    return session


class SavedJudge(SystemOneContextJudge):
    """记录实际网络载荷，解析与批次逻辑完全使用正式判官。"""
    def __init__(self, store, task_id, stop):
        super().__init__(api_key=provider.JEVMODEL_API_KEY or '', base_url=provider.JEV_BASE_URL,
                         model=provider.JEV_MODEL, timeout=provider.JEV_TIMEOUT,
                         batch_size=provider.JEV_BATCH_SIZE, max_workers=_CONFIG.savedjudge_max_workers)
        self.store, self.task_id, self.stop = store, task_id, stop
        self.name, self.model_name = 'systemone', provider.JEV_MODEL

    def judge(self, requests):
        self.store.event(self.task_id, 'jev_requests', {'items':[r.model_dump(mode='json') for r in requests]})
        results = super().judge(requests)
        self.store.event(self.task_id, 'jev_results', {'items':[r.model_dump(mode='json') for r in results]})
        return results

    def _post(self, payload):
        if self.stop.is_set():
            raise RuntimeError('evaluation_stopped')
        # 只复用同一原文、端点、模型、解析代码和完整请求都一致的已成功真实判定。
        judge_hash = hashlib.sha256((ROOT/'agent/core/perception/perception_judge.py').read_bytes()).hexdigest()
        with self.store.db() as db:
            cached = list(db.execute('''SELECT c.call_id,c.response_json,r.config_json,r.run_id
                FROM eval_calls c JOIN eval_tasks t USING(task_id) JOIN eval_runs r USING(run_id)
                WHERE c.purpose='jev' AND c.status='completed' AND c.request_z=?
                AND t.raw_hash=(SELECT raw_hash FROM eval_tasks WHERE task_id=?)
                AND c.model=? ORDER BY c.started_at LIMIT 10''', (pack(payload),self.task_id,self._model)))
        for candidate in cached:
            config = json.loads(candidate['config_json'])
            if config.get('judge_url') != self._base_url or config.get('files',{}).get('agent/core/perception/perception_judge.py') != judge_hash:
                continue
            body = json.loads(candidate['response_json'])
            cid = self.store.call_start(self.task_id, 'jev_cache', self, payload)
            with self.store.db() as db:
                db.execute("UPDATE eval_calls SET response_json=?,usage_json=?,input_tokens=NULL,output_tokens=NULL,status='cached',finished_at=? WHERE call_id=?",
                    (dumps(body),dumps({'cache_hit':True,'source_call_id':candidate['call_id']}),time.time(),cid))
            self.store.event(self.task_id,'jev_cache_hit',{'source_call_id':candidate['call_id'],'source_run':candidate['run_id'],'request_sha256':digest(payload)})
            return body
        cid = self.store.call_start(self.task_id, 'jev', self, payload)
        try:
            body = super()._post(payload)
            from agent.types.model import ModelResponse
            self.store.call_end(cid, ModelResponse(raw=body, usage=body.get('usage') or {}))
            return body
        except Exception as exc:
            self.store.call_end(cid, error=exc)
            if is_quota(exc):
                self.stop.set()
            raise


class SavedModel:
    def __init__(self, store, task_id, stop, purpose='main', max_tool_rounds=_CONFIG.savedmodel_max_tool_rounds):
        self.delegate = DoubaoModel('deepseek-v4-flash')
        self.name, self.model_name = self.delegate.name, self.delegate.model_name
        self.supports_images = False
        self.store, self.task_id, self.stop, self.purpose = store, task_id, stop, purpose
        self.count, self.max_tool_rounds = 0, max_tool_rounds

    def chat(self, messages, tools=None, **kwargs):
        if self.stop.is_set():
            raise RuntimeError('evaluation_stopped')
        if self.purpose == 'main':
            self.count += 1
            if self.count > self.max_tool_rounds:
                kwargs['tool_choice'] = {'type': 'none'}
                # 方舟曾在有schema时忽略none；终答阶段同时撤下schema并明确结束检索。
                tools = None
                messages = [*messages, {'role':'user','content':'工具调用次数已用尽。现在必须直接给出当前问题的最终文本答案，不要再调工具。已有证据不足时说明未知，不能编造。'}]
        kwargs.setdefault('temperature', 0)
        kwargs.setdefault('max_tokens', 1500)
        request = dict(messages=messages, tools=tools, options=kwargs)
        cid = self.store.call_start(self.task_id, self.purpose, self, request)
        try:
            response = self.delegate.chat(messages, tools=tools, **kwargs)
            self.store.call_end(cid, response)
            if self.purpose == 'main' and self.count > self.max_tool_rounds and response.has_tool_calls:
                with self.store.db() as db:
                    db.execute("UPDATE eval_calls SET status='failed',error='provider_ignored_final_tool_choice' WHERE call_id=?", (cid,))
                raise RuntimeError('provider_ignored_final_tool_choice')
            return response
        except Exception as exc:
            # 已返回的协议违规响应保留原始响应和真实usage。
            if 'response' not in locals():
                self.store.call_end(cid, error=exc)
            if is_quota(exc):
                self.stop.set()
            raise


class SavedPerception(PerceptionBuilder):
    def __init__(self, store, task_id, **kwargs):
        super().__init__(**kwargs)
        self.store, self.task_id = store, task_id
        if self._trace is None:
            self._trace = PerceptionTrace()

    def build(self, session, *args, **kwargs):
        result = super().build(session, *args, **kwargs)
        iteration = kwargs['iteration']
        turn = self._trace.get(result.metrics.trace_id)
        build = next(item for item in turn.builds if item.iteration == iteration)
        with self.store.db() as db:
            db.execute('INSERT INTO eval_builds VALUES(?,?,?,?,?,?)', (self.task_id, iteration,
                       pack(result.messages), dumps(result.metrics.model_dump()),
                       dumps([r.model_dump(mode='json') for r in build.records]),
                       dumps(session.context_anchor.model_dump(mode='json')) if session.context_anchor else None))
            db.executemany('INSERT INTO eval_jev_decisions VALUES(?,?,?,?)',
                           [(self.task_id, iteration, mid, dumps(v.model_dump(mode='json'))) for mid, v in session.context_verdicts.items()])
        return result


class SavedEvents(EventBus):
    def __init__(self, store, task_id):
        super().__init__()
        self.store, self.task_id = store, task_id

    def publish(self, event):
        self.store.event(self.task_id, event.type, event.data)
        super().publish(event)


class FixtureTool(Tool):
    def __init__(self, name, rows, environment):
        self.name, self.rows, self.environment = name, rows, environment
        self.description = {
            'memory_search': '已知ID或引用时精确定位；也可按关键词搜索用户、助手和工具消息。返回reference和read_offset，不含未来。',
            'memory_read': '原样复制tool:<id>或message:<id>读取数据库原文，唯一原始ID也可。使用query定位中段，或按offset/limit翻页；不要拼接文件目录。',
            'read_file': '分页读取当前检查点模拟文件，返回编号行；使用file_path，offset从1开始。',
            'bash': '模拟环境命令，只重放已记录命令，或 python inspect_fixture.py <path>；不运行本机命令。',
        }[name]
        fields = {
            'memory_search': ({'query': {'type': 'string'}, 'limit': {'type': 'integer'}}, ['query']),
            'memory_read': ({'reference': {'type': 'string'}, 'query': {'type': 'string'}, 'offset': {'type': 'integer'}, 'limit': {'type': 'integer'}}, ['reference']),
            'read_file': ({'file_path': {'type': 'string'}, 'offset': {'type': 'integer'}, 'limit': {'type': 'integer'}}, ['file_path']),
            'bash': ({'command': {'type': 'string'}, 'workdir': {'type': 'string'}}, ['command']),
        }[name]
        self.parameters = dict(type='object', properties=fields[0], required=fields[1], additionalProperties=False)

    def execute(self, arguments, *, context):
        offset = max(0, int(arguments.get('offset', 0)))
        limit = max(100, min(12000, int(arguments.get('limit', 6000))))
        def references(identity):
            prefix, sep, ident = identity.partition(':')
            if sep and prefix in ('tool', 'message'):
                return [(r, identity) for r in self.rows if
                    (prefix == 'message' and r['message_id'] == ident) or
                    (prefix == 'tool' and r['role'] == 'tool' and r.get('tool_call_id') == ident)]
            return [(r, 'message:' + r['message_id']) for r in self.rows if r['message_id'] == identity] + [
                (r, 'tool:' + r['tool_call_id']) for r in self.rows if r['role'] == 'tool' and r.get('tool_call_id') == identity]

        if self.name == 'memory_search':
            query = str(arguments.get('query') or '').strip()
            exact = references(query)
            terms = re.findall(r'[\w./-]+', query.lower())
            found = []
            candidates = exact or [(r, 'tool:' + r['tool_call_id'] if r['role'] == 'tool' else 'message:' + r['message_id']) for r in self.rows]
            if not exact and query.partition(':')[0] in ('message', 'tool'):
                candidates = []
            for row, ref in candidates:
                content = row['content']
                hits = [term for term in terms if term in content.lower()]
                if not exact and not hits:
                    continue
                match = re.search(re.escape(max(hits, key=len)), content, re.I) if hits else None
                pos = match.start() if match else 0
                found.append((len(hits), row['seq'], f'{ref} message_id={row["message_id"]} read_offset={pos}\n{content[pos:pos+800]}'))
            found.sort(reverse=True)
            count = max(1, min(10, int(arguments.get('limit', 5))))
            return ToolCallResult(output=tool_output('\n\n'.join(hit[2] for hit in found[:count]) or '当前检查点没有匹配记录。'))
        if self.name == 'memory_read':
            reference = str(arguments.get('reference') or '').strip()
            matches = references(reference)
            if len(matches) > 1:
                return ToolCallResult(ok=False, error='ID对应多类记录，请使用明确引用：' + '、'.join(ref for _, ref in matches))
            if not matches:
                return ToolCallResult(ok=False, error='reference_not_visible')
            row, reference = matches[0]
            text = row['content']
            if arguments.get('query'):
                match = re.search(re.escape(str(arguments['query'])), text[offset:], re.I)
                if not match:
                    return ToolCallResult(ok=False, error='当前引用在指定offset之后没有匹配内容')
                offset = max(offset, offset+match.start()-min(120, limit//4))
            return ToolCallResult(output=tool_output(f'reference={reference}; offset={offset}; total_chars={len(text)}; next_offset={offset+limit if offset+limit<len(text) else "end"}\n'+text[offset:offset+limit]), readback_reference=reference)
        if self.name == 'read_file':
            if not arguments.get('file_path'):
                return ToolCallResult(ok=False, error='missing_file_path')
            path = str(arguments['file_path'])
            files = self.environment.get('files', {})
            text = files.get(path)
            if text is None:
                basename = path.replace('\\', '/').rsplit('/', 1)[-1]
                candidates = sorted(key for key in files if key.replace('\\', '/').rsplit('/', 1)[-1] == basename)[:5]
                return ToolCallResult(ok=False, error='file_not_visible；请原样使用可见路径，不拼接目录。候选：'+', '.join(candidates),
                    output=tool_output('', requested_path=path, candidate_paths=candidates))
            lines = str(text).splitlines()
            count = max(1, min(160, int(arguments.get('limit', 100))))
            start = max(0, int(arguments.get('offset', 1))-1)
            return ToolCallResult(output=tool_output(f'file_path={path}; total_lines={len(lines)}\n'+'\n'.join(f'{i+1:04d}\t{line}' for i,line in enumerate(lines[start:start+count], start=start))))
        command = str(arguments.get('command') or '').strip()
        if command.startswith('python inspect_fixture.py '):
            path = command[len('python inspect_fixture.py '):].strip().strip('"\'')
            return FixtureTool('read_file', self.rows, self.environment).execute({'file_path': path}, context=context)
        pending = {}
        for row in self.rows:
            for call in row.get('tool_calls') or []:
                fn = call
                args = fn.get('arguments') or {}
                if fn['name'] == 'bash' and args.get('command') == command and (not arguments.get('workdir') or args.get('cwd') == arguments['workdir']):
                    pending[call['id']] = True
        matched = [r for r in self.rows if r.get('tool_call_id') in pending]
        if matched:
            row = matched[-1]
            return ToolCallResult(ok=not row.get('is_error', False), output=tool_output(row['content'][:12000]), error=row['content'][:1200] if row.get('is_error') else None)
        return ToolCallResult(ok=False, error='command_not_in_checkpoint_fixture')


def rule_score(question, answer):
    text = answer or ''
    return {
        'facts': {f['id']: any(re.search(p, text, re.I) for p in f['any_of']) for f in question['required_facts']},
        'forbidden_matches': [item['reason'] for item in question.get('forbidden_claims', []) if re.search(item['pattern'], text, re.I)],
        'note': '规则只报告命中；同义表达、否定和错误断言由盲评判断。',
    }


def validate_semantic(question, answer, data):
    expected = {f['id'] for f in question['required_facts']}
    facts = data.get('facts')
    if not isinstance(facts, list) or len(facts) != len(expected) or {f.get('id') for f in facts} != expected:
        raise ValueError('评分事实集合不完整')
    for fact in facts:
        if fact.get('status') not in {'present', 'absent', 'contradicted', 'uncertain'}:
            raise ValueError('评分状态无效')
        quote = fact.get('quote')
        def plain(text):
            # 只移除Markdown代码/加粗标记及折叠空白，不改词语、数字、标点和否定。
            return re.sub(r'\s+', ' ', text.replace('`','').replace('**','')).strip()
        if not isinstance(quote, str) or (quote and quote not in answer and plain(quote) not in plain(answer)) or (fact['status'] == 'present' and not quote):
            raise ValueError('评分引用不是回答原文')
    if any(type(data.get(k)) is not bool for k in ('material_error', 'forbidden_asserted')) or any(f['status'] == 'uncertain' for f in facts):
        return 'unknown', None
    correct = all(f['status'] == 'present' for f in facts) and not data['material_error'] and not data['forbidden_asserted']
    return 'known', int(correct)


def grade_task(store, task_id, stop):
    with store.db() as db:
        task = dict(db.execute('SELECT * FROM eval_tasks WHERE task_id=?', (task_id,)).fetchone())
        existing = db.execute('SELECT status FROM eval_scores WHERE task_id=? AND version=?', (task_id, SCORER_VERSION)).fetchone()
    if existing and existing['status'] != 'unknown':
        return
    question, _, _ = load_case(store, task)
    rules = rule_score(question, task['answer'])
    # 任何答案首先保存规则检查；网络裁判失败也保留已得到的答案与未知评分。
    store.save_score(task_id, 'unknown', None, rules)
    if task['status'] == 'failed':
        store.save_score(task_id, 'known', 0, rules, {'reason': '执行失败', 'error': task['error']})
        return
    payload = {k: question[k] for k in ('text', 'reference_answer', 'required_facts', 'forbidden_claims')}
    payload['answer'] = task['answer']
    try:
        response = SavedModel(store, task_id, stop, 'grade').chat([
            {'role': 'system', 'content': GRADE_PROMPT}, {'role': 'user', 'content': dumps(payload)}], max_tokens=_CONFIG.grade_task_max_tokens)
        raw = response.text.strip()
        if raw.startswith('```'):
            raw = re.sub(r'^```(?:json)?\s*|\s*```$', '', raw)
        data = json.loads(raw)
        if response.finish_reason == 'length':
            raise ValueError('评分输出被截断')
        status, correct = validate_semantic(question, task['answer'] or '', data)
        store.save_score(task_id, status, correct, rules, data)
    except Exception as exc:
        store.event(task_id, 'grading_error', {'error': safe_error(exc)})


def execute_task(store, task, config, stop):
    if stop.is_set():
        return
    task_id = task['task_id']
    with store.db() as db:
        changed = db.execute("UPDATE eval_tasks SET status='running',started_at=? WHERE task_id=? AND status='pending'", (time.time(), task_id)).rowcount
    if not changed:
        return
    try:
        question, checkpoint, rows = load_case(store, task)
        session = make_session(rows, task_id)
        enabled = task['condition'] == 'compressed'
        events = SavedEvents(store, task_id)
        perception_trace = PerceptionTrace()
        trace = AgentLoopTrace(events, perception_trace)
        tools = Tools(trace=trace)
        tools.load(EvaluationTools(*(FixtureTool(name, rows, checkpoint.get('environment', {}))
                                   for name in ('memory_read', 'memory_search', 'read_file', 'bash'))))
        tools.prepare()
        model = SavedModel(store, task_id, stop, max_tool_rounds=config['max_tool_rounds'])
        anchor_model = SavedModel(store, task_id, stop, 'anchor')
        perception_config = PerceptionConfig(output_token_limit=config['output_tokens'],
            anchor_config=AnchorConfig(enabled=enabled, compression_trigger_tokens=config['context_tokens']))
        perception = SavedPerception(store, task_id, trace=perception_trace,
            context_judge=SavedJudge(store, task_id, stop) if enabled else None,
            anchor_builder=ModelAnchorBuilder(anchor_model, config=perception_config.anchor_config) if enabled else None,
            admission_policy=AdmissionPolicy(mode=_CONFIG.execute_task_mode_when_enabled if enabled else _CONFIG.execute_task_mode_otherwise),
            config=perception_config)
        repository = EvaluationSessionRepository(store, task_id, session)
        agent = Agent(model, perception=perception, tools=tools, skills=None, trace=trace, store=repository,
            config=LoopConfig(max_iterations=config['max_tool_rounds']+1, model_retries=_CONFIG.execute_task_model_retries))
        try:
            result = run_evaluation_turn(agent, session, IdentityScope(tenant_id='mock-eval',user_id=task_id),
                                         question['text'], ephemeral_prompt=EPHEMERAL)
        finally:
            tools.stop()
        store.save_answer(task_id, result)
        store.event(task_id, 'answer_saved', {'completed': result.completed, 'error': result.error})
        grade_task(store, task_id, stop)
    except Exception as exc:
        from agent.types.conversation import TurnResult
        store.save_answer(task_id, TurnResult(completed=False, error=safe_error(exc)))
        grade_task(store, task_id, stop)
        if is_quota(exc):
            stop.set()
    with store.db() as db:
        current = db.execute('SELECT t.status,s.correct,s.status score_status FROM eval_tasks t LEFT JOIN eval_scores s USING(task_id) WHERE task_id=?', (task_id,)).fetchone()
    print(dumps(dict(task_id=task_id, question=task['question_id'], variant=task['variant'], condition=task['condition'], **dict(current))), flush=True)


def summary(store, run_id):
    with store.db() as db:
        run = dict(db.execute('SELECT * FROM eval_runs WHERE run_id=?', (run_id,)).fetchone())
        groups = [dict(r) for r in db.execute('''SELECT t.variant,t.condition,COUNT(*) planned,
            SUM(t.status='answered') answered,SUM(t.status='failed') failed,
            SUM(s.correct=1) correct,SUM(s.correct=0) incorrect,
            SUM(t.status IN ('answered','failed') AND (s.correct IS NULL)) unknown
            FROM eval_tasks t LEFT JOIN eval_scores s USING(task_id) WHERE run_id=? GROUP BY t.variant,t.condition''', (run_id,))]
        calls = [dict(r) for r in db.execute('''SELECT t.variant,t.condition,c.purpose,COUNT(*) calls,
            SUM(c.input_tokens) known_input_tokens,SUM(c.output_tokens) known_output_tokens,
            SUM(c.input_tokens IS NULL) missing_input_usage,SUM(c.status='failed') failed_calls
            FROM eval_calls c JOIN eval_tasks t USING(task_id) WHERE t.run_id=? GROUP BY t.variant,t.condition,c.purpose''', (run_id,))]
        decisions = [dict(r) for r in db.execute('''SELECT json_extract(verdict_json,'$.source') source,
            json_extract(verdict_json,'$.action') action,COUNT(*) records
            FROM eval_jev_decisions j JOIN eval_tasks t USING(task_id) WHERE t.run_id=? GROUP BY source,action''', (run_id,))]
        pairs = []
        for row in db.execute('''SELECT a.question_id,a.variant,a.task_id raw_id,b.task_id compressed_id,
            a.status raw_status,b.status compressed_status,sa.correct raw_correct,sb.correct compressed_correct
            FROM eval_tasks a JOIN eval_tasks b ON a.run_id=b.run_id AND a.question_id=b.question_id AND a.variant=b.variant
            LEFT JOIN eval_scores sa ON sa.task_id=a.task_id LEFT JOIN eval_scores sb ON sb.task_id=b.task_id
            WHERE a.run_id=? AND a.condition='raw' AND b.condition='compressed'
            AND a.status IN ('answered','failed') AND b.status IN ('answered','failed')''', (run_id,)):
            pair = dict(row)
            for condition in ('raw','compressed'):
                usage = list(db.execute("SELECT input_tokens FROM eval_calls WHERE task_id=? AND purpose='main'", (pair[condition+'_id'],)))
                pair[condition+'_input_tokens'] = sum(v[0] for v in usage) if usage and all(v[0] is not None for v in usage) else None
            before, after = pair['raw_input_tokens'], pair['compressed_input_tokens']
            pair['input_saving_ratio'] = 1-after/before if before and after is not None else None
            pairs.append(pair)
    return dict(run_id=run_id, status=run['status'], stop_reason=run['stop_reason'], groups=groups, calls=calls, decisions=decisions, pairs=pairs)
