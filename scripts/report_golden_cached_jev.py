"""只读汇总120项重答；与同题旧压缩回答配对，不调用模型。"""
import argparse
import hashlib
import json
import sqlite3
from collections import Counter
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]


def digest(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def build(database,run_id):
    db=sqlite3.connect(database.resolve().as_uri()+'?mode=ro',uri=True)
    db.row_factory=sqlite3.Row
    run=dict(db.execute('SELECT * FROM eval_runs WHERE run_id=?',(run_id,)).fetchone())
    config=json.loads(run['config_json']);parent=config['source_run'];scorer=config['scorer']
    groups=[dict(r) for r in db.execute('''SELECT t.variant,COUNT(*) planned,SUM(t.status='answered') answered,
        SUM(t.status='failed') failed,SUM(s.correct=1) correct,SUM(s.correct=0) incorrect,
        SUM(t.status='answered' AND s.correct IS NULL) unknown
        FROM eval_tasks t LEFT JOIN eval_scores s ON s.task_id=t.task_id AND s.version=?
        WHERE t.run_id=? GROUP BY t.variant''',(scorer,run_id))]
    usage=[dict(r) for r in db.execute('''SELECT t.variant,c.purpose,count(*) calls,
        SUM(c.input_tokens) known_input_tokens,SUM(c.output_tokens) known_output_tokens,
        SUM(c.input_tokens IS NULL) missing_input_usage,SUM(c.output_tokens IS NULL) missing_output_usage,
        SUM(c.status='failed') failed_calls FROM eval_calls c JOIN eval_tasks t USING(task_id)
        WHERE t.run_id=? GROUP BY t.variant,c.purpose''',(run_id,))]
    pairs=[dict(r) for r in db.execute('''SELECT n.question_id,n.variant,n.status new_status,n.task_id new_task,
        o.task_id old_task,n.raw_hash new_raw,o.raw_hash old_raw,sn.correct new_correct,so.correct old_correct
        FROM eval_tasks n JOIN eval_tasks o ON o.run_id=? AND o.condition='compressed'
        AND o.question_id=n.question_id AND o.variant=n.variant
        LEFT JOIN eval_scores sn ON sn.task_id=n.task_id AND sn.version=?
        LEFT JOIN eval_scores so ON so.task_id=o.task_id AND so.version=? WHERE n.run_id=?''',(parent,scorer,scorer,run_id))]
    transitions=Counter((p['variant'],str(p['old_correct']),str(p['new_correct'])) for p in pairs if p['new_status']=='answered')
    tool_stats=[]
    for rid in (parent,run_id):
        counts=Counter();names=Counter();errors=Counter()
        for row in db.execute('''SELECT t.variant,e.type,e.data_json FROM eval_events e JOIN eval_tasks t USING(task_id)
            WHERE t.run_id=? AND t.condition='compressed' AND e.type IN ('tool_call_start','tool_call_result','context_admission_miss')''',(rid,)):
            value=json.loads(row['data_json']);var=row['variant']
            if row['type']=='tool_call_start':
                counts[(var,'calls')]+=1;names[(var,value['name'])]+=1
            elif row['type']=='tool_call_result' and not value.get('ok'):
                counts[(var,'errors')]+=1;errors[(var,str(value.get('error')).split('；')[0])]+=1
            elif row['type']=='context_admission_miss':
                counts[(var,'pinned_readbacks')]+=1
        tool_stats.append(dict(run_id=rid,counts=[dict(variant=k[0],metric=k[1],count=v) for k,v in counts.items()],
            names=[dict(variant=k[0],name=k[1],count=v) for k,v in names.items()],
            errors=[dict(variant=k[0],error=k[1],count=v) for k,v in errors.items()]))
    records=[tuple(r) for r in db.execute('SELECT d.task_id,d.iteration,d.message_id,d.verdict_json FROM eval_jev_decisions d JOIN eval_tasks t USING(task_id) WHERE t.run_id=? AND t.condition=? ORDER BY d.task_id,d.iteration,d.message_id',(parent,'compressed'))]
    old=[tuple(r) for r in db.execute("SELECT task_id,answer FROM eval_tasks WHERE run_id=? AND condition='compressed' ORDER BY rowid",(parent,))]
    forbidden=sum(r['calls'] for r in usage if r['purpose'] in ('jev','anchor'))
    checks=dict(planned_120=len(pairs)==120,source_bindings_unchanged=all(p['new_raw']==p['old_raw'] for p in pairs),
        parent_cache_unchanged=digest(records)==config['source_cache_sha256'],parent_answers_unchanged=digest(old)==config['source_answers_sha256'],
        new_jev_calls_zero=forbidden==0,current_code_unchanged=all(hashlib.sha256((ROOT/p).read_bytes()).hexdigest()==sha for p,sha in config['files'].items()))
    db.close()
    return dict(run_id=run_id,source_run=parent,status=run['status'],stop_reason=run['stop_reason'],groups=groups,
        usage=usage,transitions=[dict(variant=k[0],old=k[1],new=k[2],count=v) for k,v in sorted(transitions.items())],
        tools=tool_stats,checks=checks,pairs=pairs,
        limitations=['这是旧JEV定案复用后重答，当前新成本不含原缓存的历史构建费用。',
            '旧完整原文组未重跑，不能当成工具链完全相同的新四组消融。',
            '沿用atomic-semantic-v2；未知评分保守不计正确，规则关键词命中不等于语义正确。'])


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database',type=Path,default=ROOT/'data/evals/complex-300k-v2-final-answer.db')
    parser.add_argument('--run-id',default='golden-jev-replay-20261015-v1')
    args=parser.parse_args();report=build(args.database,args.run_id)
    path=ROOT/'data/evals'/(args.run_id+'-report.json')
    path.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({k:report[k] for k in ('run_id','status','groups','usage','checks')},ensure_ascii=False))
