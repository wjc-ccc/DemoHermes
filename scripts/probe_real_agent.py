"""通过独立测试渠道检查正式运行链路；离线检查不调用模型。"""
from __future__ import annotations

import argparse
from dataclasses import replace
import json
import logging
import queue
import shutil
import sqlite3
import sys
import threading
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent.core.tools.bash_tools import BashTool
from agent.core.tools.file_tools import EditFileTool, ReadFileTool, WriteFileTool
from agent.core.tools.grep_tool import GrepTool
from agent.core.tools.local_support import set_cwd
from agent.types.tools import ToolInvocationContext


from agent.types.eval.probe_real_agent import ProbeRealAgentConfig
_CONFIG = ProbeRealAgentConfig()

class ProbeStore:
    """额外审计表与正式运行表使用同一个隔离数据库。"""

    def __init__(self, directory):
        self.directory = directory
        self.path = directory / 'runtime' / 'agent.db'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
        RuntimeStorage.open(self.path)
        with self.connect() as db:
            db.executescript('''CREATE TABLE IF NOT EXISTS probe_calls (
                id INTEGER PRIMARY KEY, purpose TEXT, started REAL, finished REAL,
                request_json TEXT, response_json TEXT, error TEXT);
                CREATE TABLE IF NOT EXISTS probe_turns (
                id INTEGER PRIMARY KEY, profile TEXT, user_text TEXT, reply_json TEXT, checks_json TEXT);
                CREATE TABLE IF NOT EXISTS probe_events (
                id INTEGER PRIMARY KEY, event_json TEXT);''')

    def connect(self):
        return sqlite3.connect(self.path, timeout=_CONFIG.probestore_connect_timeout)

    def call(self, purpose, request, response, error, started):
        with self.lock, self.connect() as db:
            db.execute('INSERT INTO probe_calls VALUES(NULL,?,?,?,?,?,?)', (
                purpose, started, time.time(), json.dumps(request, ensure_ascii=False),
                json.dumps(response, ensure_ascii=False), error))

    def turn(self, profile, text, reply, checks):
        with self.lock, self.connect() as db:
            db.execute('INSERT INTO probe_turns VALUES(NULL,?,?,?,?)', (
                profile, text, reply.model_dump_json(), json.dumps(checks, ensure_ascii=False)))


class RecordedModel:
    """只记录和限制调用总量，响应内容及解析全部交回正式实现。"""

    def __init__(self, model, store):
        self.model, self.store = model, store
        self.lock = threading.Lock()
        self.counts = {}
        self.input_tokens = 0
        self.stopped = False

    def __getattr__(self, name):
        return getattr(self.model, name)

    def chat(self, messages, tools=None, **kwargs):
        system = str(messages[0].get('content', '')) if messages else ''
        purpose = 'main' if tools else 'anchor' if 'AnchorBuilder' in system else 'memory'
        with self.lock:
            count = self.counts.get(purpose, 0)
            if self.stopped or count >= {'main': 40, 'anchor': 4, 'memory': 16}[purpose] or self.input_tokens >= 400000:
                raise RuntimeError('probe_call_budget_exceeded')
            self.counts[purpose] = count + 1
        kwargs['max_tokens'] = min(kwargs.get('max_tokens', 2048 if purpose == 'main' else 4096),
                                   2048 if purpose == 'main' else 4096)
        started = time.time()
        request = dict(messages=messages, tools=tools, options=kwargs)
        try:
            response = self.model.chat(messages, tools=tools, **kwargs)
        except Exception as exc:
            with self.lock:
                self.stopped = True
            self.store.call(purpose, request, None, type(exc).__name__, started)
            raise
        from agent.types.perception.trace import normalized_usage
        incoming, _ = normalized_usage(response.usage or {})
        with self.lock:
            if incoming is not None:
                self.input_tokens += incoming
        self.store.call(purpose, request, response.model_dump(mode='json'), None, started)
        return response


class RecordedJudgeHttp:
    """透传真实System One请求，落库时不保存Authorization请求头。"""

    def __init__(self, store):
        self.store, self.count = store, 0

    def post(self, url, **kwargs):
        import httpx
        if self.count >= 8:
            raise RuntimeError('probe_judge_call_limit')
        self.count += 1
        started = time.time()
        try:
            response = httpx.post(url, **kwargs)
        except Exception as exc:
            self.store.call('jev', kwargs.get('json'), None, type(exc).__name__, started)
            raise
        try:
            body = response.json()
        except ValueError:
            body = {'status_code': response.status_code, 'text': response.text[:500]}
        self.store.call('jev', kwargs.get('json'), body,
                        None if response.status_code < 400 else str(response.status_code), started)
        return response


def fixture(directory):
    workspace = directory / 'workspace'
    workspace.mkdir(parents=True, exist_ok=True)
    config = workspace / 'config.json'
    config.write_text(json.dumps({'project': 'Lyra', 'retention_days': 7, 'approved': False}, indent=2), encoding='utf-8')
    (workspace / 'verify.py').write_text(
        'import json, pathlib, sys\nc=json.loads(pathlib.Path("config.json").read_text())\n'
        'print("project="+c["project"]+" retention_days="+str(c["retention_days"]))\n'
        'sys.exit(0 if c["retention_days"] == 30 else 3)\n', encoding='utf-8')
    for name, lead, token in (
        ('train.log', 'Lyra evaluation completed: validation_accuracy=0.913; only one seed, not production approval.', 'LYRA-CKPT-47B'),
        ('legacy-ui.log', 'Archived Vega UI build; unrelated to Lyra retention and model quality.', 'VEGA-OLD-22'),
    ):
        rows = [lead]
        for n in range(1, 105):
            rows.append(f'2026-10-15T09:{n//60:02d}:{n%60:02d} shard={n:03d} samples={2048+n*17} '
                        f'loss={0.50-n*0.002:.3f} elapsed_ms={110+n*3} worker=cpu checksum={n*173:06d} '
                        'cache=warm retry=0 result=accepted')
        rows[62] = f'checkpoint_marker={token}; scope=local_debug; status=verified_once'
        (workspace / name).write_text('\n'.join(rows)+'\n', encoding='utf-8')
    return workspace


def live_probe(directory, *, resume_from=None, context_tokens=_CONFIG.live_probe_context_tokens, anchor_only=False):
    from agent.core import provider
    from agent.core.channel.baseChannel import BaseChannel
    from agent.types.agent_loop import LoopConfig
    from agent.types.memory.review_worker import MemoryReviewConfig
    from agent.core.memory.memory_scope import build_memory_scope
    from agent.core.model.registry import ModelRegistry
    from agent.core.runtime import build_runtime
    from agent.types.channel import InboundEvent, SessionSource
    from agent.types.perception.anchor import AnchorConfig
    from agent.types.perception.engine import PerceptionConfig
    from agent.types.runtime import RuntimeConfig

    class TestChannel(BaseChannel):
        name = 'test'

        def __init__(self):
            super().__init__()
            self.replies = queue.Queue()

        def start(self):
            self.status.update(start=True, connected=True)

        def parse_to_InboundEvent(self, raw):
            return InboundEvent(text=raw['text'], source=SessionSource(
                channel=self.name, chat_id=raw.get('chat_id', 'workflow'), user_id='synthetic-researcher'),
                ephemeral_prompt=('隔离测试渠道；当前系统是Windows，bash实际执行PowerShell。'
                                '只操作用户给出的测试目录，不发送邮件或外部消息，不安装依赖。'
                                '简短回答，报告工具真实错误，不编造执行结果。长期信息由后台提炼，不手动memory_edit。'))

        def deliver_to_OutboundEvent(self, reply):
            self.replies.put(reply)

        def ask(self, text, chat_id='workflow'):
            self.ingest(dict(text=text, chat_id=chat_id, message_id=uuid.uuid4().hex))
            return self.replies.get(timeout=_CONFIG.live_probe_testchannel_ask_timeout)

    directory.mkdir(parents=True, exist_ok=True)
    if (directory/'runtime/agent.db').exists():
        raise ValueError('此版本已存在运行数据，请使用新的output目录，避免重复调用')
    if resume_from is not None:
        previous = json.loads((resume_from/'result.json').read_text(encoding='utf-8'))
        workspace = Path(previous['manifest']['workspace'])
        destination = directory/'runtime/agent.db'
        destination.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect((resume_from/'runtime/agent.db').resolve().as_uri()+'?mode=ro', uri=True) as source:
            with sqlite3.connect(destination) as target:
                source.backup(target)
        if (resume_from/'runtime/memory').exists():
            shutil.copytree(resume_from/'runtime/memory', directory/'runtime/memory')
    else:
        workspace = fixture(directory)
    store = ProbeStore(directory)
    models = ModelRegistry()
    recorded = RecordedModel(ModelRegistry.default().get(), store)
    models.register(recorded, as_default=True)
    config = RuntimeConfig(data_root=directory/'runtime', workers=_CONFIG.live_probe_workers, use_memory=not anchor_only,
        loop_config=LoopConfig(max_iterations=_CONFIG.live_probe_max_iterations, model_retries=_CONFIG.live_probe_model_retries),
        perception_config=PerceptionConfig(output_token_limit=_CONFIG.live_probe_output_token_limit, anchor_config=AnchorConfig(compression_trigger_tokens=_CONFIG.live_probe_compression_trigger_tokens, keep_recent_turns=_CONFIG.live_probe_keep_recent_turns_when_enabled if anchor_only else _CONFIG.live_probe_keep_recent_turns_otherwise)),
        admission_config=provider.build_admission_policy().model_copy(update={'mode':'off' if anchor_only else 'active'}),
        memory_review_config=MemoryReviewConfig(max_attempts=_CONFIG.live_probe_max_attempts))
    runtime = build_runtime(config, model_registry=models)
    judge = runtime.loop.perception._context_judge
    if judge is not None:
        judge._client = RecordedJudgeHttp(store)
    channel = TestChannel()
    runtime.gateway.register_channel(channel)
    channel.start()
    events = runtime.events.subscribe(maxsize=5000)
    scope = build_memory_scope(channel.parse_to_InboundEvent({'text':''}).source)
    manifest = dict(provider=provider.MODEL_PROVIDER, model=provider.MODEL,
        configured_admission_mode=provider.CONTEXT_ADMISSION_MODE,
        test_admission_mode='off' if anchor_only else 'active', use_memory=not anchor_only,
        context_tokens=context_tokens, compression_trigger_tokens=45000,
        reserved_output_tokens=2048, max_iterations=_CONFIG.live_probe_max_iterations,
        judge_configured=judge is not None, workspace=str(workspace),
        limits={'main_calls':40,'anchor_calls':4,'memory_calls':16,'judge_http_calls':8,'actual_input_stop':400000},
        memory_schedule='production-default', memory_retries=1,
        note='只替换渠道输入；正式Runtime、Gateway、Agent、工具、判官、Anchor、Memory与SQLite均真实执行。')
    if resume_from is not None:
        manifest.update(continued_from=str(resume_from),
                        reused_profiles='all_previous' if anchor_only else ['environment','repair'],
                        reason='只补一次Anchor与终答，不启动后台Memory' if anchor_only else
                        '保留已完成答案与失败；小窗口容不下当前回合工具结果，扩大测试物理预算继续未完成部分。')
    (directory/'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    replies = []

    def drain():
        with store.lock, store.connect() as db:
            while True:
                try:
                    event = events.get_nowait()
                except queue.Empty:
                    break
                db.execute('INSERT INTO probe_events VALUES(NULL,?)', (event.model_dump_json(),))

    def ask(profile, text, chat_id='workflow', required=()):
        reply = channel.ask(text, chat_id)
        checks = {word:word.casefold() in reply.text.casefold() for word in required}
        store.turn(profile, text, reply, checks)
        replies.append(dict(profile=profile, text=reply.text, metadata=reply.metadata, checks=checks))
        drain()
        print(json.dumps(dict(profile=profile, error=reply.metadata.get('error'), checks=checks,
                              calls=recorded.counts), ensure_ascii=False), flush=True)
        if reply.metadata.get('error') or recorded.stopped:
            raise RuntimeError('本轮执行失败，停止自动追加对话：'+str(reply.metadata.get('error')))
        return reply

    def wait_memory(timeout=_CONFIG.live_probe_wait_memory_timeout):
        deadline = time.monotonic()+timeout
        while time.monotonic()<deadline:
            with store.connect() as db:
                active = db.execute("SELECT count(*) FROM jobs WHERE job_type='memory.extract' AND status IN ('pending','running')").fetchone()[0]
            if not active:
                return
            time.sleep(_CONFIG.live_probe_wait_memory_poll_interval)
        print(json.dumps({'memory_wait':'timeout'}, ensure_ascii=False), flush=True)

    error = None
    runtime.start()
    try:
        if anchor_only:
            ask('anchor_after_fix', '继续Lyra，不必再调工具。根据当前压缩后的上下文回答：最新已批准保留期、先前验证失败是否已修复、训练结果的单次验证边界。另说明我的技术方向和中文简洁的答复偏好。', required=('30','Python','中文'))
        else:
            if resume_from is None:
                ask('environment', f'这是我的独立Lyra测试项目，目录{workspace}。我是计算机研究生，主要用Python研究大模型和Agent；长期偏好中文简洁答复、改代码前先验证。请记住这些稳定信息。先read_file读取config.json，再用bash在该目录运行python verify.py和python --version；说明实际验证结果。本轮不要修复。', required=('7',))
                ask('repair', f'现在正式更正：Lyra项目保留期从7天改为30天，并已批准此变更。请先完整读取{workspace / "config.json"}，用edit_file只修改retention_days为30、approved为true，再运行python verify.py确认通过。后续均以30天为准。', required=('30',))
            ask('training_log', f'用read_file读取{workspace / "train.log"}，总结评测结果与适用边界，说明只有一次验证；先不抄写中间checkpoint_marker。无需继续改配置。', required=('0.913',))
            ask('unrelated_log', f'本轮转而审查归档Vega界面日志。用read_file读取{workspace / "legacy-ui.log"}并判断它能否作为Lyra项目批准证据，只需简短结论。')
            ask('readback', '从此前对话中的Lyra训练工具回执，找回中间的checkpoint_marker原值以及验证次数边界。使用原文检索/读回工具，不重新执行训练。', required=('LYRA-CKPT-47B',))
            ask('shell_error', f'请用bash在{workspace}执行Get-Item -LiteralPath ./missing-live-probe。这个文件预期不存在，报告工具是否失败以及错误；不要创建它，也不需要修复。', required=('不存在',))
            wait_memory()
            with runtime.storage.db.read() as db:
                raw_sessions = db.execute('SELECT session_json FROM sessions').fetchall()
            anchors_before = [json.loads(r[0]).get('context_anchor') for r in raw_sessions]
            if not any(anchors_before):
                perception = runtime.loop.perception
                perception._admission_policy = perception._admission_policy.model_copy(update={'mode':'off'})
                anchor_config = replace(perception.config.anchor_config, compression_trigger_tokens=14000, keep_recent_turns=1)
                perception.config = replace(perception.config, anchor_config=anchor_config)
                perception._anchor_builder.config = anchor_config
                manifest['anchor_probe_override'] = {'admission_mode':'off','compression_trigger_tokens':14000,'keep_recent_turns':1,
                                                   'reason':'单独验证Anchor触发与事实保留，避免JEV先降量使Anchor无需运行'}
                (directory/'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
            ask('anchor_retention', '继续Lyra，不必再调工具。根据当前上下文回答：最新已批准保留期、先前验证失败是否已修复、训练结果的证据边界。另说明我的长期技术方向和答复语言偏好。', required=('30','Python','中文'))
            wait_memory()
            cards_before = [item.model_dump(mode='json') for item in runtime.storage.memory.search(scope, limit=100)]
            (directory/'cards-before-new-session.json').write_text(json.dumps(cards_before, ensure_ascii=False, indent=2), encoding='utf-8')
            ask('cross_session_memory', '这是新会话。请用memory_search查找我的长期技术背景、回答偏好以及Lyra项目当前批准的保留期，必要时memory_read；不能猜。简短列出结论与来源。', chat_id='fresh', required=('Python','中文','30'))
    except Exception as exc:
        error = type(exc).__name__+': '+str(exc)
        print(json.dumps({'stopped':error}, ensure_ascii=False), flush=True)
    finally:
        runtime.stop()
        drain()
        with runtime.storage.db.read() as db:
            saved_sessions = [json.loads(r[0]) for r in db.execute('SELECT session_json FROM sessions')]
            tools = [dict(zip(
                ('tool_call_id','tool_name','status','arguments_json','result_text','error_text','effect_state'), row))
                for row in db.execute(
                    "SELECT tool_call_id,tool_name,status,arguments_json,json_extract(result_json,'$.text'),error_text,effect_state FROM tool_calls")]
            jobs = [dict(zip(('id','job_type','status','attempt_count','last_error'), r))
                    for r in db.execute('SELECT id,job_type,status,attempt_count,last_error FROM jobs')]
        report = dict(error=error, manifest=manifest, replies=replies, calls=recorded.counts,
            input_tokens=recorded.input_tokens, sessions=saved_sessions, tools=tools, jobs=jobs,
            cards=[item.model_dump(mode='json') for item in runtime.storage.memory.search(scope, limit=100)])
        (directory/'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        print(json.dumps({'report':str(directory/'result.json'),'calls':recorded.counts,
                          'cards':len(report['cards']),'error':error}, ensure_ascii=False), flush=True)
    return report


def offline_tools(directory: Path) -> dict:
    workspace = directory / 'workspace'
    workspace.mkdir(parents=True, exist_ok=True)
    context = ToolInvocationContext(session_id='real-tool-smoke')
    set_cwd(context.session_id, workspace)
    path = workspace / 'notes.txt'
    results = []

    def check(name, tool, arguments, expected_ok=True, contains=None):
        result = tool.execute(arguments, context=context)
        passed = result.ok == expected_ok and (contains is None or contains in result.text)
        results.append(dict(name=name, passed=passed, expected_ok=expected_ok,
                            arguments=arguments, result=result.model_dump(mode='json')))

    check('写入真实文件', WriteFileTool(), {'file_path': str(path), 'content': 'project=Lyra\nretention_days=7\n'})
    check('读取真实文件', ReadFileTool(), {'file_path': str(path)}, contains='retention_days=7')
    check('修改已读文件', EditFileTool(), {'file_path': str(path), 'old_string': 'retention_days=7', 'new_string': 'retention_days=30'})
    check('搜索修改结果', GrepTool(), {'path': str(path), 'pattern': 'retention_days=30', 'output_mode': 'content'}, contains='retention_days=30')
    check('运行真实Python', BashTool(), {'command': 'python -c "print(6*7)"', 'workdir': str(workspace), 'timeout': 10000}, contains='42')
    check('进程失败正确上报', BashTool(), {'command': 'python -c "import sys; sys.exit(7)"', 'workdir': str(workspace), 'timeout': 10000}, expected_ok=False)
    check('PowerShell错误正确上报', BashTool(), {'command': "Get-Item -LiteralPath './nonexistent-file-actual-probe'", 'workdir': str(workspace), 'timeout': 10000}, expected_ok=False)
    check('文件不存在正确上报', ReadFileTool(), {'file_path': str(workspace / 'absent.txt')}, expected_ok=False)
    report = dict(mode='offline-real-tools', checks=results, passed=sum(r['passed'] for r in results), total=len(results))
    (directory / 'offline-tools.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({k:report[k] for k in ('mode', 'passed', 'total')}, ensure_ascii=False), flush=True)
    print(json.dumps([{'name':r['name'],'error':r['result']['error'],'actual_ok':r['result']['ok']} for r in results if not r['passed']], ensure_ascii=False), flush=True)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT / 'data/diagnostics/agent-live-20261015-v1')
    parser.add_argument('--offline-tools', action='store_true')
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--resume-from', type=Path)
    parser.add_argument('--context-tokens', type=int, default=_CONFIG.context_tokens)
    parser.add_argument('--anchor-only', action='store_true')
    args = parser.parse_args()
    args.output = args.output.resolve()
    if args.offline_tools:
        report = offline_tools(args.output)
        raise SystemExit(0 if report['passed'] == report['total'] else 1)
    if args.live:
        logging.basicConfig(level=logging.WARNING)
        report = live_probe(args.output, resume_from=args.resume_from.resolve() if args.resume_from else None,
                            context_tokens=args.context_tokens, anchor_only=args.anchor_only)
        raise SystemExit(1 if report['error'] else 0)
    parser.error('请选择--offline-tools或--live')


if __name__ == '__main__':
    main()
