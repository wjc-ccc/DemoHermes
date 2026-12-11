"""仅重答长短120项，按原迭代复用JEV定案；禁止判官与Anchor模型调用。"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT/'scripts'))
from agent.types.perception.anchor import AnchorConfig
from golden_eval import (EvalStore, DATABASE, SavedPerception, SavedModel, SavedEvents,
    FixtureTool, make_session, load_case, grade_task, summary, dumps, digest, safe_error, EPHEMERAL,
    Agent, AgentLoopTrace, PerceptionTrace, Tools,
    PerceptionBuilder, PerceptionConfig, AdmissionPolicy, Message, LoopConfig, provider)
from run_golden_ablation import frozen_config, protocol_check, source_fingerprint
from agent.types.context import AdmissionVerdict
from agent.types.tools import ToolSnapshot
from agent.types.memory.scope import IdentityScope
from scripts.evaluation_agent import EvaluationTools, EvaluationSessionRepository, run_evaluation_turn

SOURCE = 'golden-ablation-20261015-v3'
RUN = 'golden-jev-replay-20261015-v1'


class NoJudge:
    def judge(self, requests):
        if requests:
            raise RuntimeError('本运行禁止新增JEV判定')
        return []


def cache_frames(records, visible):
    """只继承原始可见消息的首次定案，不继承旧回答导致的读回钉住。"""
    frames = {}
    seen = set()
    for row in sorted(records, key=lambda r:r['iteration']):
        mid = row['message_id']
        if mid not in visible or mid in seen:
            continue
        value = json.loads(row['verdict_json'])
        if value.get('missed'):
            raise ValueError('首次缓存已带旧运行读回状态，拒绝混用')
        verdict = AdmissionVerdict.model_validate(value)
        if verdict.message_id != mid:
            raise ValueError('缓存消息ID不一致')
        frames.setdefault(row['iteration'], {})[mid] = verdict
        seen.add(mid)
    return frames


def release(session, frames, iteration):
    added = []
    for when, values in sorted(frames.items()):
        if when > iteration:
            continue
        for mid, verdict in values.items():
            if mid not in session.context_verdicts:
                session.context_verdicts[mid] = verdict
                added.append(mid)
    return added


class ReplayPerception(SavedPerception):
    def __init__(self, store, task_id, frames, source_task, **kwargs):
        super().__init__(store, task_id, **kwargs)
        self.frames, self.source_task = frames, source_task

    def build(self, session, *args, **kwargs):
        added = release(session, self.frames, kwargs['iteration'])
        self.store.event(self.task_id, 'jev_replay', dict(source_task=self.source_task,
            iteration=kwargs['iteration'], added=added, cached=len(session.context_verdicts)))
        result = super().build(session, *args, **kwargs)
        if result.metrics.admission_judged_count or result.metrics.admission_judge_failures or result.metrics.anchor_builder_attempts:
            raise RuntimeError('离线缓存约束被破坏，停止主模型作答')
        return result


def load_cache(store, source_task, rows):
    with store.db() as db:
        records = [dict(r) for r in db.execute('SELECT iteration,message_id,verdict_json FROM eval_jev_decisions WHERE task_id=? ORDER BY iteration,message_id', (source_task,))]
    return cache_frames(records, {r['message_id'] for r in rows})


from agent.types.eval.run_golden_cached_jev import RunGoldenCachedJevConfig
_CONFIG = RunGoldenCachedJevConfig()

def prepare(store, args):
    config = frozen_config(store, SimpleNamespace(exclude_run=None,context_tokens=_CONFIG.prepare_context_tokens,
        output_tokens=_CONFIG.prepare_output_tokens,max_tool_rounds=_CONFIG.prepare_max_tool_rounds,workers=args.workers))
    config['files']['scripts/run_golden_cached_jev.py'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    config['code_sha256'] = digest(config['files'])
    config.update(source_run=args.source_run,judge_mode='offline_replay_per_iteration',conditions=['compressed'])
    config['admission']['max_judged'] = 0
    config['perception']['anchor_enabled'] = False
    with store.db() as db:
        parent = db.execute('SELECT config_json FROM eval_runs WHERE run_id=?',(args.source_run,)).fetchone()
        if parent is None or json.loads(parent[0])['dataset_sha256'] != config['dataset_sha256']:
            raise ValueError('源运行不存在或题库已变化')
        sources = [dict(r) for r in db.execute("SELECT * FROM eval_tasks WHERE run_id=? AND condition='compressed' ORDER BY rowid",(args.source_run,))]
        if len(sources)!=120 or any(t['status']!='answered' for t in sources):
            raise ValueError('源运行必须具有完整长短120项已保存回答')
        records = [tuple(r) for r in db.execute('SELECT d.task_id,d.iteration,d.message_id,d.verdict_json FROM eval_jev_decisions d JOIN eval_tasks t USING(task_id) WHERE t.run_id=? AND t.condition=? ORDER BY d.task_id,d.iteration,d.message_id',(args.source_run,'compressed'))]
        config['source_cache_sha256'] = digest(records)
        config['source_answers_sha256'] = digest([(t['task_id'],t['answer']) for t in sources])
        config['source_tasks'] = {digest([args.run_id,t['question_id'],t['variant'],'compressed'])[:24]:t['task_id'] for t in sources}
        old = db.execute('SELECT fingerprint FROM eval_runs WHERE run_id=?',(args.run_id,)).fetchone()
        if old:
            if old[0]!=digest(config):
                raise ValueError('配置、代码或缓存改变，必须使用新run-id')
            return config
        db.execute('INSERT INTO eval_runs VALUES(?,?,?,?,?,?,?)',(args.run_id,digest(config),dumps(config),'prepared',None,time.time(),None))
        for t in sources:
            tid = digest([args.run_id,t['question_id'],t['variant'],'compressed'])[:24]
            db.execute('INSERT INTO eval_tasks(task_id,run_id,question_id,raw_hash,variant,condition,status) VALUES(?,?,?,?,?,?,?)',
                (tid,args.run_id,t['question_id'],t['raw_hash'],t['variant'],'compressed','pending'))
    return config


def preflight(store, run_id, config):
    totals = {'long':[], 'short':[]}
    cached = {'long':0,'short':0}
    with store.db() as db:
        tasks = [dict(t) for t in db.execute('SELECT * FROM eval_tasks WHERE run_id=? ORDER BY rowid',(run_id,))]
    for task in tasks:
        q, cp, rows = load_case(store,task)
        frames = load_cache(store,config['source_tasks'][task['task_id']],rows)
        session = make_session(rows,task['task_id'])
        release(session,frames,1)
        cached[task['variant']] += bool(frames)
        session.add_message(Message(role='user',content_text=q['text']))
        tools = [FixtureTool(name,rows,cp.get('environment',{})) for name in ('memory_read','memory_search','read_file','bash')]
        tools = ToolSnapshot(schemas=tuple(t.to_openai_schema() for t in tools))
        result = PerceptionBuilder(context_judge=NoJudge(),admission_policy=AdmissionPolicy(mode=_CONFIG.preflight_mode,max_judged=_CONFIG.preflight_max_judged),
            config=PerceptionConfig(anchor_config=AnchorConfig(enabled=_CONFIG.preflight_enabled))).build(session,snapshots=(tools,),ephemeral_prompt=EPHEMERAL)
        protocol_check(result.messages)
        assert result.metrics.admission_judged_count==0 and result.metrics.anchor_builder_attempts==0
        totals[task['variant']].append(len(result.messages))
    return dict(planned=len(tasks),cached_tasks=cached,new_jev_calls=0,anchor_calls=0,
        first_requests={k:dict(count=len(v),message_counts=v) for k,v in totals.items()},
        note='Token 用量只读取 API usage；预检只核对消息协议。')


def execute(store,task,config,stop):
    if stop.is_set():
        return
    tid = task['task_id']
    with store.db() as db:
        changed = db.execute("UPDATE eval_tasks SET status='running',started_at=? WHERE task_id=? AND status='pending'",(time.time(),tid)).rowcount
    if not changed:
        return
    try:
        q, cp, rows = load_case(store,task)
        frames = load_cache(store,config['source_tasks'][tid],rows)
        session = make_session(rows,tid)
        trace = AgentLoopTrace(SavedEvents(store,tid),PerceptionTrace())
        tools = Tools(trace=trace)
        tools.load(EvaluationTools(*(FixtureTool(name,rows,cp.get('environment',{}))
                                   for name in ('memory_read','memory_search','read_file','bash'))))
        tools.prepare()
        perception = ReplayPerception(store,tid,frames,config['source_tasks'][tid],trace=trace.perception,
            context_judge=NoJudge(),admission_policy=AdmissionPolicy(mode=_CONFIG.execute_mode,max_judged=_CONFIG.execute_max_judged),
            config=PerceptionConfig(anchor_config=AnchorConfig(enabled=_CONFIG.execute_enabled)))
        repository = EvaluationSessionRepository(store, tid, session)
        agent = Agent(SavedModel(store,tid,stop,max_tool_rounds=_CONFIG.execute_max_tool_rounds),perception=perception,
            tools=tools,skills=None,trace=trace,store=repository,
            config=LoopConfig(max_iterations=_CONFIG.execute_max_iterations,model_retries=_CONFIG.execute_model_retries))
        try:
            result = run_evaluation_turn(agent,session,IdentityScope(tenant_id='mock-eval',user_id=tid),
                                         q['text'],ephemeral_prompt=EPHEMERAL)
        finally:
            tools.stop()
        store.save_answer(tid,result)
        store.event(tid,'answer_saved',dict(completed=result.completed,error=result.error))
        if not result.completed:
            stop.set()
        grade_task(store,tid,stop)
    except Exception as exc:
        stop.set()
        with store.db() as db:
            current = db.execute('SELECT status FROM eval_tasks WHERE task_id=?',(tid,)).fetchone()[0]
        if current == 'running':
            from agent.types.conversation import TurnResult
            store.save_answer(tid,TurnResult(completed=False,error=safe_error(exc)))
            grade_task(store,tid,stop)
    with store.db() as db:
        row = dict(db.execute('SELECT t.status,s.status score_status,s.correct FROM eval_tasks t LEFT JOIN eval_scores s ON s.task_id=t.task_id AND s.version=? WHERE t.task_id=?',('atomic-semantic-v2',tid)).fetchone())
    print(dumps(dict(question=task['question_id'],variant=task['variant'],**row)),flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database',type=Path,default=DATABASE)
    parser.add_argument('--run-id',default=RUN)
    parser.add_argument('--source-run',default=SOURCE)
    parser.add_argument('--workers',type=int,choices=_CONFIG.workers_choices,default=_CONFIG.workers)
    parser.add_argument('--prepare-only',action='store_true')
    parser.add_argument('--summary',action='store_true')
    parser.add_argument('--limit',type=int)
    args = parser.parse_args()
    store = EvalStore(args.database)
    if args.summary:
        print(dumps(summary(store,args.run_id)))
        return
    store.initialize()
    config = prepare(store,args)
    path = ROOT/'data/evals'/(args.run_id+'-preflight.json')
    if path.exists():
        check = json.loads(path.read_text(encoding='utf-8'))
        if check['fingerprint']!=digest(config):
            raise ValueError('预检指纹变化')
    else:
        check = dict(fingerprint=digest(config),checks=preflight(store,args.run_id,config))
        path.write_text(json.dumps(check,ensure_ascii=False,indent=2),encoding='utf-8')
    print(dumps(dict(run_id=args.run_id,**check['checks'])),flush=True)
    if args.prepare_only:
        return
    if not provider.DOUBAO_API_KEY:
        raise ValueError('Flash密钥缺失')
    stop = threading.Event()
    with store.db() as db:
        if db.execute("SELECT count(*) FROM eval_tasks WHERE run_id=? AND status='running'",(args.run_id,)).fetchone()[0]:
            raise ValueError('仍有未确认终态的任务，禁止重复启动')
        to_grade = [r[0] for r in db.execute("SELECT t.task_id FROM eval_tasks t LEFT JOIN eval_scores s ON s.task_id=t.task_id AND s.version=? WHERE t.run_id=? AND t.status='answered' AND s.correct IS NULL AND NOT EXISTS(SELECT 1 FROM eval_calls c WHERE c.task_id=t.task_id AND c.purpose='grade')",('atomic-semantic-v2',args.run_id))]
        tasks = [dict(t) for t in db.execute("SELECT * FROM eval_tasks WHERE run_id=? AND status='pending' ORDER BY rowid",(args.run_id,))]
        db.execute("UPDATE eval_runs SET status='running',finished_at=NULL WHERE run_id=?",(args.run_id,))
    for tid in to_grade:
        if stop.is_set():
            break
        grade_task(store,tid,stop)
    random.Random(20261015).shuffle(tasks)
    if args.limit is not None:
        tasks = tasks[:args.limit]
    try:
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            for index in range(0,len(tasks),args.workers):
                if stop.is_set():
                    break
                futures = [pool.submit(execute,store,t,config,stop) for t in tasks[index:index+args.workers]]
                for future in futures:
                    future.result()
                with store.db() as db:
                    forbidden = db.execute("SELECT count(*) FROM eval_calls c JOIN eval_tasks t USING(task_id) WHERE t.run_id=? AND c.purpose IN ('jev','anchor')",(args.run_id,)).fetchone()[0]
                    if forbidden:
                        raise RuntimeError('检测到禁止的辅助模型调用')
    finally:
        with store.db() as db:
            pending = db.execute("SELECT count(*) FROM eval_tasks WHERE run_id=? AND status='pending'",(args.run_id,)).fetchone()[0]
            unknown = db.execute("SELECT count(*) FROM eval_tasks t LEFT JOIN eval_scores s ON s.task_id=t.task_id AND s.version=? WHERE t.run_id=? AND s.correct IS NULL",('atomic-semantic-v2',args.run_id)).fetchone()[0]
            status = 'stopped' if stop.is_set() else 'partial' if pending or unknown else 'completed'
            db.execute('UPDATE eval_runs SET status=?,stop_reason=?,finished_at=? WHERE run_id=?',
                (status,'接口或执行失败，停止新增派发；已有答案不重抽' if stop.is_set() else None,time.time(),args.run_id))
        if source_fingerprint(store)!=config['dataset_sha256']:
            raise RuntimeError('原始题库指纹变化')
        report = summary(store,args.run_id)
        (ROOT/'data/evals'/(args.run_id+'-summary.json')).write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
        print(dumps(dict(run_id=args.run_id,status=status,groups=report['groups'],calls=report['calls'])),flush=True)


if __name__ == '__main__':
    main()
