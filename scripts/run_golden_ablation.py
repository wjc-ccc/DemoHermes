"""运行当前唯一黄金题库；默认并发两路，每个答案即时落库并盲评。"""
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

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'scripts'))
from agent.types.perception.anchor import AnchorConfig

from golden_eval import (DATABASE, EPHEMERAL, GRADE_PROMPT, SCORER_VERSION,
    EvalStore, PerceptionBuilder, PerceptionConfig, AdmissionPolicy, Message, dumps, digest, execute_task, grade_task, load_case,
    make_session, provider, summary)


def source_fingerprint(store):
    sha = hashlib.sha256()
    with store.db() as db:
        for table in ('dataset', 'scenarios', 'raw_versions', 'messages', 'checkpoints', 'questions', 'question_inputs'):
            sha.update(table.encode())
            for row in db.execute(f'SELECT * FROM {table} ORDER BY rowid'):
                sha.update(dumps(tuple(row)).encode())
                sha.update(b'\n')
    return sha.hexdigest()


def frozen_config(store, args):
    files = sorted([*ROOT.glob('agent/core/**/*.py'), *ROOT.glob('agent/types/**/*.py'),
                    ROOT/'scripts/golden_eval.py', ROOT/'scripts/run_golden_ablation.py'])
    code = {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
    exclusions = []
    if args.exclude_run:
        with store.db() as db:
            exclusions = [dict(r) for r in db.execute("SELECT task_id,question_id,variant,condition FROM eval_tasks WHERE run_id=? AND status IN ('answered','failed','running') ORDER BY task_id", (args.exclude_run,))]
    return dict(dataset_sha256=source_fingerprint(store), code_sha256=digest(code), files=code,
        context_tokens=args.context_tokens, output_tokens=args.output_tokens,
        max_tool_rounds=args.max_tool_rounds, workers=args.workers,
        model='deepseek-v4-flash', provider='doubao', main_url=provider.DOUBAO_BASE_URL,
        judge=provider.JEV_MODEL, judge_url=provider.JEV_BASE_URL,
        judge_timeout=provider.JEV_TIMEOUT, judge_batch_size=provider.JEV_BATCH_SIZE, judge_workers=1,
        admission=AdmissionPolicy(mode=_CONFIG.frozen_config_mode).model_dump(mode='json'),
        perception=dict(anchor_enabled=True, keep_recent_turns=2,
                        compression_trigger_tokens=None, provider_anchor_output_limit=4096),
        retry_count=0, seed=20261015, scorer=SCORER_VERSION,
        exclude_run=args.exclude_run, excluded_tasks=exclusions,
        ephemeral_sha256=digest(EPHEMERAL), grade_prompt_sha256=digest(GRADE_PROMPT))


def create_run(store, run_id, config):
    fingerprint = digest(config)
    with store.db() as db:
        existing = db.execute('SELECT fingerprint FROM eval_runs WHERE run_id=?', (run_id,)).fetchone()
        if existing:
            if existing[0] != fingerprint:
                raise ValueError('代码、配置或数据已变更，必须使用新的 run-id')
            return
        db.execute('INSERT INTO eval_runs VALUES(?,?,?,?,?,?,?)', (run_id, fingerprint, dumps(config), 'prepared', None, time.time(), None))
        inputs = list(db.execute('''SELECT q.question_id,r.raw_hash,r.variant FROM questions q
            JOIN question_inputs i USING(question_id) JOIN raw_versions r USING(raw_hash)
            JOIN scenarios s ON s.scenario_id=q.scenario_id ORDER BY s.rowid,q.question_id,r.variant'''))
        for row in inputs:
            for condition in ('raw', 'compressed'):
                task_id = digest([run_id, row['question_id'], row['variant'], condition])[:24]
                previous = next((item for item in config['excluded_tasks'] if item['question_id']==row['question_id'] and item['variant']==row['variant'] and item['condition']==condition), None)
                db.execute('INSERT INTO eval_tasks(task_id,run_id,question_id,raw_hash,variant,condition,status) VALUES(?,?,?,?,?,?,?)',
                           (task_id, run_id, row['question_id'], row['raw_hash'], row['variant'], condition, 'previous_version' if previous else 'pending'))
                if previous:
                    db.execute('UPDATE eval_tasks SET result_json=? WHERE task_id=?', (dumps({'previous_run':config['exclude_run'],'previous_task':previous['task_id'],'reason':'保留已有答案，不自动重抽；旧模拟接口有误，不混入本版本质量统计'}),task_id))


def protocol_check(messages):
    pending = set()
    for message in messages:
        if message.get('tool_calls'):
            if pending:
                raise ValueError('未完成的工具协议配对')
            pending = {call['id'] for call in message['tool_calls']}
        elif message['role'] == 'tool':
            cid = message.get('tool_call_id')
            if cid not in pending:
                raise ValueError('没有匹配请求的工具结果')
            pending.remove(cid)
        elif pending:
            raise ValueError('工具结果尚未收齐就进入下一条文本')
    if pending:
        raise ValueError('检查点截断工具批次')


def preflight(store, run_id, config):
    totals = {'long': [], 'short': []}
    with store.db() as db:
        tasks = [dict(r) for r in db.execute("SELECT * FROM eval_tasks WHERE run_id=? AND condition='raw' ORDER BY rowid", (run_id,))]
    for task in tasks:
        question, _, rows = load_case(store, task)
        for fact in question['required_facts']:
            for pattern in fact['any_of']:
                import re
                re.compile(pattern)
        visible = {r['message_id'] for r in rows}
        evidence = set(question['evidence_message_ids'])
        for fact in question['required_facts']:
            evidence.update(fact['evidence_message_ids'])
        if not evidence <= visible:
            raise ValueError('问题证据超出可见历史：'+question['question_id'])
        session = make_session(rows, task['task_id'])
        session.add_message(Message(role='user', content_text=question['text']))
        result = PerceptionBuilder(admission_policy=AdmissionPolicy(mode=_CONFIG.preflight_mode),
            config=PerceptionConfig(anchor_config=AnchorConfig(enabled=_CONFIG.preflight_enabled))).build(session, ephemeral_prompt=EPHEMERAL)
        protocol_check(result.messages)
        if sum(m['role'] != 'system' for m in result.messages) != sum(r['role'] != 'system' for r in rows)+1:
            raise ValueError('完整历史对照发生丢弃')
        totals[task['variant']].append(len(result.messages))
    return {variant: dict(inputs=len(values), message_counts=values) for variant, values in totals.items()}


from agent.types.eval.run_golden_ablation import RunGoldenAblationConfig
_CONFIG = RunGoldenAblationConfig()

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', type=Path, default=DATABASE)
    parser.add_argument('--run-id', default='golden-ablation-20261015-v3')
    parser.add_argument('--exclude-run', help='跳过指定旧版本已经尝试的项目，保留原答案不重抽')
    parser.add_argument('--stop', action='store_true', help='请求在当前批次结束后停止派发')
    parser.add_argument('--workers', type=int, choices=_CONFIG.workers_choices, default=_CONFIG.workers)
    parser.add_argument('--context-tokens', type=int, default=_CONFIG.context_tokens)
    parser.add_argument('--output-tokens', type=int, default=_CONFIG.output_tokens)
    parser.add_argument('--max-tool-rounds', type=int, choices=_CONFIG.max_tool_rounds_choices, default=_CONFIG.max_tool_rounds)
    parser.add_argument('--prepare-only', action='store_true')
    parser.add_argument('--summary', action='store_true')
    parser.add_argument('--limit', type=int)
    args = parser.parse_args()
    store = EvalStore(args.database)
    store.initialize()
    if args.stop:
        with store.db() as db:
            db.execute("UPDATE eval_runs SET status='stop_requested',stop_reason='请求在当前批次结束后停止' WHERE run_id=? AND status='running'", (args.run_id,))
        return
    if args.summary:
        print(dumps(summary(store, args.run_id)))
        return
    config = frozen_config(store, args)
    create_run(store, args.run_id, config)
    preflight_path = ROOT / 'data/evals' / (args.run_id+'-preflight.json')
    if not preflight_path.exists():
        data = preflight(store, args.run_id, config)
        preflight_path.write_text(json.dumps(dict(fingerprint=digest(config), checks=data), ensure_ascii=False, indent=2), encoding='utf-8')
    else:
        data = json.loads(preflight_path.read_text(encoding='utf-8'))
        if data['fingerprint'] != digest(config):
            raise ValueError('预检查与冻结版本不匹配')
        data = data['checks']
    print(dumps({'run_id':args.run_id, 'preflight':data}), flush=True)
    if args.prepare_only:
        return
    if not provider.DOUBAO_API_KEY or not provider.JEVMODEL_API_KEY:
        raise ValueError('真实主模型或 JEV 密钥缺失，不能把先验替代成真实判官实验')
    stop = threading.Event()
    with store.db() as db:
        running = db.execute("SELECT count(*) FROM eval_tasks WHERE run_id=? AND status='running'", (args.run_id,)).fetchone()[0]
        if running:
            raise ValueError('存在尚未确认终态的执行任务，拒绝重复启动或重抽答案')
        db.execute("UPDATE eval_runs SET status='running',stop_reason=NULL,finished_at=NULL WHERE run_id=?", (args.run_id,))
        to_grade = [r[0] for r in db.execute("SELECT t.task_id FROM eval_tasks t LEFT JOIN eval_scores s USING(task_id) WHERE t.run_id=? AND t.status IN ('answered','failed') AND (s.status IS NULL OR s.status='unknown')", (args.run_id,))]
    for task_id in to_grade:
        if stop.is_set():
            break
        grade_task(store, task_id, stop)
    with store.db() as db:
        tasks = [dict(r) for r in db.execute("SELECT * FROM eval_tasks WHERE run_id=? AND status='pending' ORDER BY rowid", (args.run_id,))]
    # 每题四份条件先后随机，始终使用同一冻结历史；首题四份作为设施检查。
    grouped = {}
    for task in tasks:
        grouped.setdefault(task['question_id'], []).append(task)
    randomizer = random.Random(config['seed'])
    ordered = []
    for group in grouped.values():
        randomizer.shuffle(group)
        ordered.extend(group)
    if args.limit is not None:
        ordered = ordered[:args.limit]
    try:
        with ThreadPoolExecutor(max_workers=args.workers, thread_name_prefix='golden-eval') as pool:
            batches = [ordered[i:i+args.workers] for i in range(0,min(4,len(ordered)),args.workers)]
            if args.workers == 3 and len(ordered) > 3:
                batches = [ordered[:3], ordered[3:4]]
            batches.extend(ordered[i:i+args.workers] for i in range(4,len(ordered),args.workers))
            completed = 0
            for batch in batches:
                if stop.is_set():
                    break
                with store.db() as db:
                    if db.execute('SELECT status FROM eval_runs WHERE run_id=?', (args.run_id,)).fetchone()[0] == 'stop_requested':
                        break
                futures = [pool.submit(execute_task, store, task, config, stop) for task in batch]
                for future in futures:
                    future.result()
                completed += len(batch)
                if completed == 4:
                    with store.db() as db:
                        attempted = db.execute("SELECT count(*) FROM eval_tasks WHERE run_id=? AND status IN ('answered','failed')", (args.run_id,)).fetchone()[0]
                        judge_ok = db.execute("SELECT count(*) FROM eval_jev_decisions j JOIN eval_tasks t USING(task_id) WHERE t.run_id=? AND json_extract(j.verdict_json,'$.source')='judge'", (args.run_id,)).fetchone()[0]
                        execution_failed = db.execute("SELECT count(*) FROM eval_tasks WHERE run_id=? AND status='failed'", (args.run_id,)).fetchone()[0]
                    if attempted <= 4 and (not judge_ok or execution_failed):
                        stop.set()
                        with store.db() as db:
                            reason = '首题存在执行失败，停止批量消费' if execution_failed else '首题没有真实 JEV 有效判定，停止批量消费'
                            db.execute("UPDATE eval_runs SET stop_reason=? WHERE run_id=?", (reason, args.run_id))
    finally:
        with store.db() as db:
            pending = db.execute("SELECT count(*) FROM eval_tasks WHERE run_id=? AND status IN ('pending','previous_version')", (args.run_id,)).fetchone()[0]
            unknown = db.execute("SELECT count(*) FROM eval_tasks t LEFT JOIN eval_scores s USING(task_id) WHERE t.run_id=? AND (s.status IS NULL OR s.status='unknown')", (args.run_id,)).fetchone()[0]
            status = 'stopped' if stop.is_set() else 'partial' if pending or unknown else 'completed'
            db.execute("UPDATE eval_runs SET status=?,stop_reason=COALESCE(stop_reason,?),finished_at=? WHERE run_id=?", (status, '额度或限流错误，已停止派发' if stop.is_set() else None, time.time(), args.run_id))
        if source_fingerprint(store) != config['dataset_sha256']:
            raise RuntimeError('原始数据指纹发生变化')
        report = summary(store, args.run_id)
        (ROOT/'data/evals'/(args.run_id+'-summary.json')).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        print(dumps(report), flush=True)


if __name__ == '__main__':
    main()
