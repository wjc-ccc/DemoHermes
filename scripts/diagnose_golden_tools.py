"""离线重放已保存的工具请求，核对原文读回是否可达；不调用模型。"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
sys.path.insert(0,str(ROOT/'scripts'))
from golden_eval import EvalStore,FixtureTool,load_case,dumps,unpack

PARENT='golden-ablation-20261015-v3'


def task_for(store, question, variant='long', condition='compressed'):
    with store.db() as db:
        row=db.execute('SELECT * FROM eval_tasks WHERE run_id=? AND question_id=? AND variant=? AND condition=?',
                       (PARENT,question,variant,condition)).fetchone()
    return dict(row)


def diagnose(store):
    with store.db() as db:
        starts=[dict(row) for row in db.execute("SELECT e.task_id,e.data_json,e.event_id FROM eval_events e JOIN eval_tasks t USING(task_id) WHERE t.run_id=? AND e.type='tool_call_start' ORDER BY e.event_id",(PARENT,))]
        results={}
        for row in db.execute("SELECT e.data_json FROM eval_events e JOIN eval_tasks t USING(task_id) WHERE t.run_id=? AND e.type='tool_call_result'",(PARENT,)):
            value=json.loads(row[0]);results[value['tool_call_id']]=value
    replay=[];cache={}
    for event in starts:
        if event['task_id'] not in cache:
            with store.db() as db:
                task=dict(db.execute('SELECT * FROM eval_tasks WHERE task_id=?',(event['task_id'],)).fetchone())
            question,cp,rows=load_case(store,task)
            cache[event['task_id']]=(task,cp,rows)
        task,cp,rows=cache[event['task_id']]
        request=json.loads(event['data_json']);name=request['name'];args=request['arguments']
        recorded=results.get(request['tool_call_id'])
        if name not in ('read_file','bash','memory_read','memory_search'):
            ok,error=False,'tool_not_registered'
        else:
            result=FixtureTool(name,rows,cp.get('environment',{})).execute(args,context=None)
            ok,error=result.ok,result.error
        replay.append(dict(task_id=event['task_id'],question_id=task['question_id'],variant=task['variant'],condition=task['condition'],
            tool=name,arguments=args,recorded_ok=recorded.get('ok') if recorded else None,
            replay_ok=ok,error=error,consistent=recorded is not None and recorded['ok']==ok))

    email=task_for(store,'email_handling_01_q2');_,cp,rows=load_case(store,email)
    read=FixtureTool('read_file',rows,cp['environment'])
    bad_path='evidence/_300k_v1/email_handling_01/cp2/checkpoint-state.md'
    wrong=read.execute({'file_path':bad_path},context=None)
    right=read.execute({'file_path':'checkpoint-state.md'},context=None)
    search=FixtureTool('memory_search',rows,cp['environment'])
    date_query=search.execute({'query':'周四'},context=None)
    marker='mail-email_handling_01-cp2-0204000'
    specific_query=search.execute({'query':marker},context=None)
    date_message=next(r for r in rows if '周四 18:00' in r['content'] and r['role']=='user')
    direct_user=FixtureTool('memory_read',rows,cp['environment']).execute({'reference':'message:'+date_message['message_id']},context=None)

    paper=task_for(store,'paper_analysis_03_q1');_,pcp,prows=load_case(store,paper)
    marker_paper='evidence-paper_analysis_03-cp1-0104000'
    ps=FixtureTool('memory_search',prows,pcp['environment']).execute({'query':marker_paper},context=None)
    refs=re.findall(r'tool:([^\s]+)',ps.text)
    pages=[FixtureTool('memory_read',prows,pcp['environment']).execute({'reference':'tool:'+ref},context=None) for ref in refs[:5]]
    with store.db() as db:
        build=db.execute('SELECT messages_z FROM eval_builds WHERE task_id=? AND iteration=1',(paper['task_id'],)).fetchone()
    messages=unpack(build[0]);mid='paper_analysis_03_300k_v1_s1_002_result'
    source=next(r for r in prows if r['message_id']==mid)
    projected=next(m for m in messages if m.get('tool_call_id')==source['tool_call_id'])
    literal=FixtureTool('memory_read',prows,pcp['environment']).execute({'reference':'tool:'+source['tool_call_id']},context=None)
    return dict(parent=PARENT,replayed=len(replay),recorded_errors=sum(item['recorded_ok'] is False for item in replay),
        replay_disagreements=sum(not item['consistent'] for item in replay),
        error_types=dict(Counter(item['error'] for item in replay if not item['replay_ok'])),
        tools=dict(Counter(item['tool'] for item in replay)),
        minimal_path_repro=dict(wrong_path=bad_path,wrong_ok=wrong.ok,wrong_error=wrong.error,
            real_path='checkpoint-state.md',real_ok=right.ok,real_output=right.text),
        history_search=dict(query='周四',result=date_query.text,user_message_id=date_message['message_id'],
            user_reference_in_search=('message:'+date_message['message_id']) in date_query.text,
            user_read_ok=direct_user.ok,user_read_contains_date='周四 18:00' in direct_user.text,
            exact_batch_search_has_reference='tool:' in specific_query.text),
        paper_recovery=dict(query=marker_paper,search_result=ps.text,source_chars=len(source['content']),
            target_offset=source['content'].find(marker_paper),projected_chars=len(projected['content']),
            target_in_projection=marker_paper in projected['content'],direct_read_ok=literal.ok,
            direct_read_contains_target=marker_paper in literal.text,
            direct_read_contains_12=bool(re.search(r'raw=12;reported=12',literal.text)),
            search_top5_default_pages_have_target=any(marker_paper in p.text for p in pages)),
        replay=replay)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--assert-healthy',action='store_true')
    args=parser.parse_args()
    report=diagnose(EvalStore())
    path=ROOT/'data/evals/golden-tools-diagnosis-20261015.json'
    path.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(dumps({k:v for k,v in report.items() if k!='replay'}))
    if args.assert_healthy:
        assert report['minimal_path_repro']['wrong_ok'],'复现：已有记录的模型路径读取失败'
        assert report['history_search']['user_reference_in_search'],'复现：搜索无法召回用户更正消息'


if __name__=='__main__':
    main()
