"""只读生成配对质量、整轮实际用量和失败报告，不调用模型。"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT/'scripts'))
from golden_eval import DATABASE, EvalStore, dumps


def usage(calls, purposes):
    selected = [c for c in calls if c['purpose'] in purposes]
    if not selected or any(c['input_tokens'] is None or c['output_tokens'] is None for c in selected):
        return None
    return sum(c['input_tokens']+c['output_tokens'] for c in selected)


def incoming(calls):
    selected = [c for c in calls if c['purpose']=='main']
    if not selected or any(c['input_tokens'] is None for c in selected):
        return None
    return sum(c['input_tokens'] for c in selected)


def cluster_interval(pairs):
    clusters = defaultdict(list)
    for pair in pairs:
        clusters[pair['scenario_id']].append((pair['compressed_correct'] or 0)-(pair['raw_correct'] or 0))
    if len(clusters) < 5:
        return dict(status='样本场景不足', scenario_count=len(clusters), interval=None)
    keys = list(clusters)
    rng = random.Random(20261015)
    estimates = []
    for _ in range(2000):
        sample = [difference for key in rng.choices(keys,k=len(keys)) for difference in clusters[key]]
        estimates.append(sum(sample)/len(sample))
    estimates.sort()
    lower, upper = estimates[49], estimates[1949]
    return dict(status='支持下降不超过2个百分点' if lower >= -0.02 else '证据不足或不满足非劣要求',
                scenario_count=len(clusters), interval=[lower,upper])


def build_report(store, run_id):
    with store.db() as db:
        run = dict(db.execute('SELECT * FROM eval_runs WHERE run_id=?', (run_id,)).fetchone())
        config = json.loads(run['config_json'])
        # 显式绑定本运行冻结的评分版本，后续追加复核版本不会重复计数。
        tasks = [dict(row) for row in db.execute('''SELECT t.*,q.scenario_id,s.category,
            sc.status score_status,sc.correct,sc.semantic_json
            FROM eval_tasks t JOIN questions q USING(question_id) JOIN scenarios s USING(scenario_id)
            LEFT JOIN eval_scores sc ON sc.task_id=t.task_id AND sc.version=?
            WHERE t.run_id=? ORDER BY t.rowid''', (config['scorer'],run_id))]
        calls = [dict(row) for row in db.execute('''SELECT c.task_id,c.purpose,c.status,c.input_tokens,c.output_tokens,
            c.error,c.started_at,c.finished_at FROM eval_calls c JOIN eval_tasks t USING(task_id) WHERE t.run_id=?''',(run_id,))]
        metrics = [json.loads(row[0]) for row in db.execute('SELECT b.metrics_json FROM eval_builds b JOIN eval_tasks t USING(task_id) WHERE t.run_id=?',(run_id,))]
        readbacks = db.execute("SELECT count(*) FROM eval_events e JOIN eval_tasks t USING(task_id) WHERE t.run_id=? AND e.type='tool_call_start' AND json_extract(e.data_json,'$.name')='memory_read'",(run_id,)).fetchone()[0]
        first_requests = {}
        for row in db.execute("SELECT c.task_id,c.request_z FROM eval_calls c JOIN eval_tasks t USING(task_id) WHERE t.run_id=? AND c.purpose='main' ORDER BY c.started_at",(run_id,)):
            if row['task_id'] not in first_requests:
                first_requests[row['task_id']]=hashlib.sha256(row['request_z']).hexdigest()
    by_task = defaultdict(list)
    for call in calls:
        by_task[call['task_id']].append(call)
    completed = [t for t in tasks if t['status'] in ('answered','failed')]
    index = {(t['question_id'],t['variant'],t['condition']): t for t in completed}
    pairs = []
    for task in completed:
        if task['condition'] != 'raw':
            continue
        other = index.get((task['question_id'],task['variant'],'compressed'))
        if not other:
            continue
        pair = dict(question_id=task['question_id'],scenario_id=task['scenario_id'],category=task['category'],variant=task['variant'],
                    raw_correct=task['correct'],compressed_correct=other['correct'])
        pair['identical_first_request'] = bool(first_requests.get(task['task_id'])) and first_requests.get(task['task_id'])==first_requests.get(other['task_id'])
        for label, item in (('raw',task),('compressed',other)):
            history = by_task[item['task_id']]
            pair[label+'_main_input'] = incoming(history)
            pair[label+'_product_tokens'] = usage(history, {'main','jev','jev_cache','anchor'})
            pair[label+'_main_calls'] = sum(c['purpose']=='main' for c in history)
            pair[label+'_error'] = item['error']
        for metric in ('main_input','product_tokens'):
            before,after = pair['raw_'+metric],pair['compressed_'+metric]
            pair[metric+'_saving'] = 1-after/before if before and after is not None else None
        pairs.append(pair)
    strata = []
    for variant in ('long','short'):
        selected = [p for p in pairs if p['variant']==variant]
        if not selected:
            continue
        row = dict(variant=variant,pairs=len(selected),raw_correct=sum(p['raw_correct']==1 for p in selected),
                   compressed_correct=sum(p['compressed_correct']==1 for p in selected),
                   identical_first_request_pairs=sum(p['identical_first_request'] for p in selected),
                   unknown_answers=sum(p[k] is None for p in selected for k in ('raw_correct','compressed_correct')),
                   quality_interval=cluster_interval(selected))
        row['paired_quality_difference'] = (row['compressed_correct']-row['raw_correct'])/len(selected)
        for metric in ('main_input','product_tokens'):
            measurable = [p for p in selected if p[metric+'_saving'] is not None]
            before = sum(p['raw_'+metric] for p in measurable)
            after = sum(p['compressed_'+metric] for p in measurable)
            row[metric] = dict(pairs=len(measurable),missing_usage_pairs=len(selected)-len(measurable),
                raw_tokens=before,compressed_tokens=after,total_saving=1-after/before if before else None,
                mean_case_saving=sum(p[metric+'_saving'] for p in measurable)/len(measurable) if measurable else None,
                saving_win_rate=sum(p[metric+'_saving']>0 for p in measurable)/len(measurable) if measurable else None)
        strata.append(row)
    failures = Counter()
    review = []
    for task in completed:
        if task['error']:
            failures['执行失败:'+task['error']] += 1
        if task['correct'] is None:
            failures['评分未知'] += 1
        if task['correct']==0 and not task['error']:
            failures['答案未满足全部事实'] += 1
        if task['correct'] != 1:
            review.append(dict(task_id=task['task_id'],question_id=task['question_id'],variant=task['variant'],condition=task['condition'],
                               correct=task['correct'],error=task['error']))
    sampled = random.Random(20261015).sample(completed,min(len(completed),max(1,len(completed)//10))) if completed else []
    review_ids = {t['task_id'] for t in review}
    for task in sampled:
        if task['task_id'] not in review_ids:
            review.append(dict(task_id=task['task_id'],question_id=task['question_id'],variant=task['variant'],condition=task['condition'],reason='10%固定抽样'))
    purpose_usage = []
    for purpose in sorted({c['purpose'] for c in calls}):
        group = [c for c in calls if c['purpose']==purpose]
        purpose_usage.append(dict(purpose=purpose,calls=len(group),known_input_tokens=sum(c['input_tokens'] or 0 for c in group),
            known_output_tokens=sum(c['output_tokens'] or 0 for c in group),missing_input_usage=sum(c['input_tokens'] is None for c in group),
            missing_output_usage=sum(c['output_tokens'] is None for c in group),running_calls=sum(c['status']=='running' for c in group)))
    return dict(run_id=run_id,status=run['status'],stop_reason=run['stop_reason'],
        coverage=dict(planned=len(tasks),answered=sum(t['status']=='answered' for t in tasks),failed=sum(t['status']=='failed' for t in tasks),
                      pending=sum(t['status']=='pending' for t in tasks),running=sum(t['status']=='running' for t in tasks),
                      scenarios_with_attempts=len({t['scenario_id'] for t in completed}),questions_with_attempts=len({t['question_id'] for t in completed})),
        strata=strata,usage=purpose_usage,readback_calls=readbacks,
        anchor_builds=sum(m['anchor_status'] in ('created','extended') for m in metrics),failures=dict(failures),pairs=pairs,review_queue=review,
        limitations=['未知保守不计正确；评分成本和协议检查单列，未混入产品成本。',
            'usage缺失配对不计算节省，但保留在质量分母和失败统计中。',
            'token总量不等于金额；JEV与Flash单价不同。',
            '首次请求完全相同的配对属于未压缩对照；后续工具轨迹及质量差异不能直接归因于压缩。',
            '同模型盲评存在偏差；不把局部样本外推成全题库结论。'])


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-id',default='golden-ablation-20261015-v3')
    parser.add_argument('--database',type=Path,default=DATABASE)
    args=parser.parse_args()
    report=build_report(EvalStore(args.database),args.run_id)
    path=ROOT/'data/evals'/(args.run_id+'-report.json')
    path.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(dumps({k:v for k,v in report.items() if k not in ('pairs','review_queue')}))


if __name__=='__main__':
    main()
