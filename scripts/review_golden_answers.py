"""低成本盲审已有错误/未知及其同题对照；不重新回答黄金题。"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
sys.path.insert(0,str(ROOT/'scripts'))
from golden_eval import EvalStore,load_case,dumps,digest,pack,unpack,safe_error
from agent.core.model.doubao import DoubaoModel
from agent.types.perception.trace import normalized_usage

PARENT='golden-ablation-20261015-v3'
REVIEW='golden-cheap-review-20261015-v1'
from agent.types.eval.review_golden_answers import ReviewGoldenAnswersConfig
_CONFIG = ReviewGoldenAnswersConfig()

PROMPT=_CONFIG.prompt


def initialize(store):
    with store.db() as db:
        db.executescript('''
        CREATE TABLE IF NOT EXISTS eval_review_runs(
          review_id TEXT PRIMARY KEY,parent_run_id TEXT NOT NULL,fingerprint TEXT NOT NULL,
          config_json TEXT NOT NULL,status TEXT NOT NULL,stop_reason TEXT,created_at REAL NOT NULL,finished_at REAL);
        CREATE TABLE IF NOT EXISTS eval_pair_reviews(
          review_id TEXT NOT NULL REFERENCES eval_review_runs,question_id TEXT NOT NULL,
          variant TEXT NOT NULL,task_a TEXT NOT NULL REFERENCES eval_tasks,task_b TEXT NOT NULL REFERENCES eval_tasks,
          input_hash TEXT NOT NULL,request_z BLOB NOT NULL,status TEXT NOT NULL,response_json TEXT,
          result_json TEXT,usage_json TEXT,input_tokens INTEGER,output_tokens INTEGER,error TEXT,
          started_at REAL,finished_at REAL,PRIMARY KEY(review_id,question_id,variant));
        ''')


def snippet(text,patterns,width=220):
    hits=[]
    for pattern in patterns:
        match=re.search(pattern,text,re.I)
        if match:
            hits.append(text[max(0,match.start()-width):match.end()+width])
    if len(text)<=700:
        return text
    return '\n[…]\n'.join(dict.fromkeys(hits))[:750] if hits else text[:450]


def packet(store,first,second):
    question,checkpoint,rows=load_case(store,first)
    indexed={row['message_id']:row for row in rows}
    facts=[];evidence={}
    for i,fact in enumerate(question['required_facts'],1):
        sources=[]
        for mid in fact['evidence_message_ids']:
            row=indexed.get(mid)
            if row is None:
                raise ValueError('复核证据超出checkpoint')
            if any(re.search(pattern,row['content'],re.I) for pattern in fact['any_of']):
                sources.append(row)
        sources=sorted(sources,key=lambda r:r['seq'],reverse=True)[:2]
        alias=f'F{i:02d}'
        refs=[]
        for row in sources:
            ref=alias+'_'+str(len(refs)+1)
            evidence[ref]=dict(message_id=row['message_id'],role=row['role'],seq=row['seq'],
                excerpt=snippet(row['content'],fact['any_of']))
            refs.append(ref)
        facts.append(dict(id=alias,original_id=fact['id'],patterns=fact['any_of'],evidence_refs=refs))
    # 使用当前问题中出现的批次ID提取完整记录，避免把相邻批次的值配错。
    marker_fact=next((f for f in question['required_facts'] if f['id'] in ('v31_domain_case','v31_isolated_failure_case')),None)
    records=[]
    if marker_fact:
        for mid in marker_fact['evidence_message_ids']:
            row=indexed[mid]
            for line in row['content'].splitlines():
                if any(re.search(pattern,line,re.I) for pattern in marker_fact['any_of']):
                    records.append(dict(message_id=mid,line=line[:1600]))
    current_files=[]
    files=checkpoint.get('environment',{}).get('files',{})
    paths=re.findall(r'新增工件\s+(.+?)\s*的首条',question['text'])
    if not paths and '源码' in question['text'] and 'project.py' in files:
        paths=['project.py']
    for path in paths:
        if path in files:
            body=str(files[path]);current_files.append(dict(path=path,numbered_content='\n'.join(f'{i:04d} {line}' for i,line in enumerate(body.splitlines(),1))[:2600]))
    mapping=[first,second]
    random.Random(digest([question['question_id'],first['variant']])).shuffle(mapping)
    payload=dict(question=question['text'],reference_answer=question['reference_answer'],required_facts=facts,
        forbidden_claims=question.get('forbidden_claims',[]),evidence=evidence,
        target_records=records,current_checkpoint_files=current_files,
        answers={label:task['answer'] for label,task in zip(('A','B'),mapping)})
    request=dict(messages=[{'role':'system','content':PROMPT},{'role':'user','content':dumps(payload)}],
                 options={'temperature':0,'max_tokens':1800})
    return mapping,request


def parse_review(response,request):
    text=response.text.strip()
    if text.startswith('```'):
        text=re.sub(r'^```(?:json)?\s*|\s*```$','',text)
    value=json.loads(text)
    payload=json.loads(request['messages'][1]['content'])
    expected={fact['id'] for fact in payload['required_facts']}
    if response.finish_reason=='length':
        raise ValueError('复核输出截断')
    for label in ('A','B'):
        answer=value.get(label,{})
        facts=answer.get('facts')
        if not isinstance(facts,dict) or set(facts)!=expected:
            raise ValueError('复核事实键不完整')
        if any(state not in {'met','missing','contradicted','uncertain'} for state in facts.values()):
            raise ValueError('复核事实状态无效')
        if answer.get('extra_error') not in {'none','present','uncertain'}:
            raise ValueError('复核额外错误状态无效')
        if not isinstance(answer.get('reason'),str) or not isinstance(answer.get('error_types'),list):
            raise ValueError('复核理由缺失')
        if any(state in {'missing','contradicted'} for state in facts.values()) or answer['extra_error']=='present':
            answer['correct']=False
        elif all(state=='met' for state in facts.values()) and answer['extra_error']=='none':
            answer['correct']=True
        else:
            answer['correct']=None
    if value.get('evidence_status') not in {'supported','conflict','insufficient'}:
        raise ValueError('复核证据状态无效')
    if value['evidence_status']!='supported':
        # 证据有歧义时保留逐事实判断，但不输出确定的整题真值。
        for label in ('A','B'):
            value[label]['against_reference_correct']=value[label]['correct']
            value[label]['correct']=None
    return value


def prepare(store,review_id):
    from run_golden_ablation import source_fingerprint
    with store.db() as db:
        parent=json.loads(db.execute('SELECT config_json FROM eval_runs WHERE run_id=?',(PARENT,)).fetchone()[0])
        tasks=[dict(row) for row in db.execute('''SELECT t.*,s.correct original_correct,s.status original_score_status
            FROM eval_tasks t LEFT JOIN eval_scores s ON s.task_id=t.task_id AND s.version=?
            WHERE t.run_id=? ORDER BY t.rowid''',(parent['scorer'],PARENT))]
    if source_fingerprint(store)!=parent['dataset_sha256']:
        raise ValueError('题库指纹变化，停止复核')
    pairs={}
    for task in tasks:
        pairs.setdefault((task['question_id'],task['variant']),{})[task['condition']]=task
    selected=[pair for pair in pairs.values() if any(t['original_correct']!=1 for t in pair.values())]
    config=dict(parent=PARENT,source_sha256=parent['dataset_sha256'],model='deepseek-v4-flash',provider='doubao',
                prompt_sha256=digest(PROMPT),script_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                source_answers_sha256=digest([(t['task_id'],t['answer'],t['original_correct']) for t in tasks]),
                pairs=len(selected),retry_count=0,output_tokens=_CONFIG.prepare_output_tokens)
    fingerprint=digest(config)
    with store.db() as db:
        old=db.execute('SELECT fingerprint FROM eval_review_runs WHERE review_id=?',(review_id,)).fetchone()
        if old:
            if old[0]!=fingerprint:
                raise ValueError('复核配置或原答案变化，必须新建复核版本')
            return config
        db.execute('INSERT INTO eval_review_runs VALUES(?,?,?,?,?,?,?,?)',
                   (review_id,PARENT,fingerprint,dumps(config),'prepared',None,time.time(),None))
    for pair in selected:
        mapping,request=packet(store,pair['raw'],pair['compressed'])
        with store.db() as db:
            db.execute('INSERT INTO eval_pair_reviews(review_id,question_id,variant,task_a,task_b,input_hash,request_z,status) VALUES(?,?,?,?,?,?,?,?)',
                (review_id,pair['raw']['question_id'],pair['raw']['variant'],mapping[0]['task_id'],mapping[1]['task_id'],digest(request),pack(request),'pending'))
    info=dict(review_id=review_id,pairs=len(selected),answers=len(selected)*2,
        original_bad_or_unknown=sum(t['original_correct']!=1 for t in tasks))
    (ROOT/'data/evals'/(review_id+'-plan.json')).write_text(json.dumps(info,ensure_ascii=False,indent=2),encoding='utf-8')
    print(dumps(info),flush=True)
    return config


def run_one(store,review_id,unit,stop):
    if stop.is_set():
        return
    key=(review_id,unit['question_id'],unit['variant'])
    with store.db() as db:
        updated=db.execute("UPDATE eval_pair_reviews SET status='running',started_at=? WHERE review_id=? AND question_id=? AND variant=? AND status='pending'",(time.time(),*key)).rowcount
    if not updated:
        return
    request=unpack(unit['request_z']);response=None
    try:
        response=DoubaoModel('deepseek-v4-flash').chat(request['messages'],tools=None,**request['options'])
        # 原始输出和usage先落库，之后的解析失败不能抹去已付费结果。
        incoming,outgoing=normalized_usage(response.usage or {})
        with store.db() as db:
            db.execute('UPDATE eval_pair_reviews SET response_json=?,usage_json=?,input_tokens=?,output_tokens=? WHERE review_id=? AND question_id=? AND variant=?',
                (dumps(response.raw),dumps(response.usage) if response.usage else None,incoming,outgoing,*key))
        result=parse_review(response,request)
        with store.db() as db:
            db.execute("UPDATE eval_pair_reviews SET status='completed',result_json=?,finished_at=? WHERE review_id=? AND question_id=? AND variant=?",(dumps(result),time.time(),*key))
        print(dumps(dict(question_id=unit['question_id'],variant=unit['variant'],A=result['A']['correct'],B=result['B']['correct'],evidence=result['evidence_status'])),flush=True)
    except Exception as exc:
        with store.db() as db:
            db.execute("UPDATE eval_pair_reviews SET status='failed',error=?,finished_at=? WHERE review_id=? AND question_id=? AND variant=?",(safe_error(exc),time.time(),*key))
        stop.set()
        print(dumps({'failed_question':unit['question_id'],'error':safe_error(exc)}),flush=True)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--review-id',default=REVIEW)
    parser.add_argument('--prepare-only',action='store_true')
    parser.add_argument('--limit',type=int)
    args=parser.parse_args()
    store=EvalStore();initialize(store);prepare(store,args.review_id)
    if args.prepare_only:
        return
    with store.db() as db:
        if db.execute("SELECT count(*) FROM eval_pair_reviews WHERE review_id=? AND status='running'",(args.review_id,)).fetchone()[0]:
            raise ValueError('存在未确认终态的复核请求，禁止重复启动')
        units=[dict(row) for row in db.execute("SELECT * FROM eval_pair_reviews WHERE review_id=? AND status='pending' ORDER BY rowid",(args.review_id,))]
        if db.execute("SELECT count(*) FROM eval_pair_reviews WHERE review_id=? AND status='failed'",(args.review_id,)).fetchone()[0]:
            raise ValueError('已有失败请求，先核对原因，不自动重付费')
        db.execute("UPDATE eval_review_runs SET status='running',finished_at=NULL WHERE review_id=?",(args.review_id,))
    pilot=[('python_env_01_q1','long'),('paper_analysis_03_q1','long'),('email_handling_01_q2','long'),
           ('feishu_revision_02_q2','long'),('paper_analysis_03_q3','short'),('python_env_01_q1','short')]
    units.sort(key=lambda u:pilot.index((u['question_id'],u['variant'])) if (u['question_id'],u['variant']) in pilot else len(pilot))
    if args.limit:
        units=units[:args.limit]
    stop=threading.Event()
    try:
        # 第一份先校验协议，避免格式错误扩散为整批付费失败。
        if units:
            run_one(store,args.review_id,units[0],stop)
        with ThreadPoolExecutor(max_workers=_CONFIG.main_max_workers) as pool:
            for start in range(1,len(units),2):
                if stop.is_set():
                    break
                futures=[pool.submit(run_one,store,args.review_id,u,stop) for u in units[start:start+2]]
                for future in futures:
                    future.result()
    finally:
        with store.db() as db:
            counts=dict(db.execute('SELECT status,count(*) FROM eval_pair_reviews WHERE review_id=? GROUP BY status',(args.review_id,)))
            status='stopped' if stop.is_set() else 'partial' if counts.get('pending',0) else 'completed'
            db.execute('UPDATE eval_review_runs SET status=?,stop_reason=?,finished_at=? WHERE review_id=?',
                (status,'复核请求或解析失败，停止新增调用' if stop.is_set() else None,time.time(),args.review_id))
        print(dumps(dict(review_id=args.review_id,status=status,counts=counts)),flush=True)


if __name__=='__main__':
    main()
