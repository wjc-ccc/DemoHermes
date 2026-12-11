"""全题库已知ID检验：正式SQLite读取、分页原文一致性和checkpoint可见性。无模型调用。"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.core.storage.sqlite.memory_retrieval import MemoryRetriever
from agent.core.memory.tools import MemoryReadTool
from agent.types.memory.scope import IdentityScope
from agent.types.tools import ToolInvocationContext
from scripts.golden_eval import FixtureTool


def fingerprint(conn):
    sha = hashlib.sha256()
    for table in ('dataset', 'scenarios', 'raw_versions', 'messages', 'checkpoints', 'questions', 'question_inputs'):
        sha.update(table.encode())
        for row in conn.execute(f'SELECT * FROM {table} ORDER BY rowid'):
            sha.update(json.dumps(tuple(row), ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode())
            sha.update(b'\n')
    return sha.hexdigest()


def verify(source, output):
    start = time.time()
    conn = sqlite3.connect(source.resolve().as_uri()+'?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    before = fingerprint(conn)
    counts = Counter()
    failures = []
    cases = []

    def check(ok, name, **detail):
        counts[name+'_total'] += 1
        counts[name+'_passed'] += bool(ok)
        if not ok:
            counts['failures'] += 1
            if len(failures) < 100:
                failures.append(dict(check=name, **detail))

    with tempfile.TemporaryDirectory(prefix='known-id-corpus-') as directory:
        for index, raw in enumerate(conn.execute('SELECT * FROM raw_versions ORDER BY rowid')):
            rows = [json.loads(r[0]) for r in conn.execute('SELECT message_json FROM messages WHERE raw_hash=? ORDER BY seq', (raw['raw_hash'],))]
            expected = {'message:'+r['message_id']:r['content'] for r in rows if r['role'] in ('user','assistant','tool')}
            expected.update({'tool:'+r['tool_call_id']:r['content'] for r in rows if r['role']=='tool'})
            storage = RuntimeStorage.open(Path(directory)/f'raw-{index}.db')
            scope = IdentityScope(user_id=f'raw-{index}')
            foreign = IdentityScope(user_id='foreign')
            session = storage.sessions.get_or_create('raw', scope=scope)
            with storage.db.write() as db:
                db.executemany('INSERT INTO messages(message_id,session_id,turn_id,seq_id,role,content_text,source_type,created_at,message_json) VALUES(?,?,?,?,?,?,?,?,?)',
                    [(r['message_id'],session.session_id,None,r['seq'],r['role'],r['content'],'user_authored',r['seq']+1,json.dumps(r,ensure_ascii=False)) for r in rows])
                db.executemany(
                    'INSERT INTO tool_calls(tool_call_id,session_id,turn_id,tool_name,status,created_at,result_json,error_text) '
                    'VALUES(?,?,?,?,?,?,?,?)',
                    [(r['tool_call_id'],session.session_id,None,'bash','error' if r.get('is_error') else 'success',r['seq']+1,
                      json.dumps({"text": "" if r.get('is_error') else r['content']}, ensure_ascii=False),
                      r['content'] if r.get('is_error') else None)
                     for r in rows if r['role']=='tool'])
            retriever = MemoryRetriever(storage.db)
            for ref, body in expected.items():
                page = retriever.read(scope, ref, limit=4000)
                parts = []
                while page is not None:
                    parts.append(page.content)
                    if page.next_offset is None:
                        break
                    page = retriever.read(scope, ref, offset=page.next_offset, limit=4000)
                check(''.join(parts)==body and page is not None, 'production_full_read', raw=raw['raw_hash'], reference=ref)
                check([h.reference for h in retriever.search(scope,ref)]==[ref], 'production_exact_search', reference=ref)
                bare = ref.partition(':')[2]
                found = retriever.read(scope, bare)
                check(found is not None and found.reference==ref and found.content==body[:2000], 'production_bare_read', reference=ref)
                check(ref in {h.reference for h in retriever.search(scope,bare)}, 'production_bare_search', reference=ref)
                check(retriever.read(foreign,ref) is None and not retriever.search(foreign,ref), 'production_scope_denial', reference=ref)

            for cp in conn.execute('SELECT * FROM checkpoints WHERE raw_hash=? ORDER BY end_seq', (raw['raw_hash'],)):
                prefix = [r for r in rows if r['seq']<=cp['end_seq']]
                environment = json.loads(cp['checkpoint_json']).get('environment',{})
                read = FixtureTool('memory_read',prefix,environment)
                search = FixtureTool('memory_search',prefix,environment)
                refs = {'message:'+r['message_id']:r['content'] for r in prefix if r['role'] in ('user','assistant','tool')}
                refs.update({'tool:'+r['tool_call_id']:r['content'] for r in prefix if r['role']=='tool'})
                for ref, body in refs.items():
                    result = read.execute({'reference':ref},context=None)
                    check(result.ok and result.readback_reference==ref and result.text.partition('\n')[2]==body[:6000],
                          'fixture_known_read', checkpoint=cp['checkpoint_id'], reference=ref)
                    check(ref+' message_id=' in search.execute({'query':ref},context=None).text,
                          'fixture_known_search', checkpoint=cp['checkpoint_id'], reference=ref)
                future = next((r for r in rows if r['seq']>cp['end_seq']),None)
                if future:
                    ref = 'message:'+future['message_id']
                    check(not read.execute({'reference':ref},context=None).ok and ref+' message_id=' not in search.execute({'query':ref},context=None).text,
                          'fixture_future_denial', checkpoint=cp['checkpoint_id'], reference=ref)
                for entry in conn.execute('SELECT q.question_json FROM questions q JOIN question_inputs i USING(question_id) WHERE i.raw_hash=?', (raw['raw_hash'],)):
                    q = json.loads(entry[0])
                    if q['checkpoint_id'] != cp['checkpoint_id']:
                        continue
                    fact = next((f for f in q['required_facts'] if f['id'] in ('v31_domain_case','v31_isolated_failure_case')),None)
                    if not fact:
                        continue
                    marker = next(re.search(p,q['text'],re.I).group() for p in fact['any_of'] if re.search(p,q['text'],re.I))
                    result = search.execute({'query':marker},context=None)
                    match = re.search(r'^(tool:[^\s]+).*?read_offset=(\d+)',result.text)
                    if match:
                        ref, offset = match[1], int(match[2])
                        page = read.execute({'reference':ref,'offset':offset,'limit':1200},context=None)
                        check(page.ok and marker in page.text.partition('\n')[2], 'fixture_target_page', question=q['question_id'])
                        actual = MemoryReadTool(retriever).execute({'reference':ref,'query':marker},
                            context=ToolInvocationContext(memory_scope=scope))
                        check(actual.ok and marker in actual.output['content'], 'production_target_page', question=q['question_id'])
                    else:
                        check(False,'fixture_target_page',question=q['question_id'])
                counts['checkpoint_inputs'] += 1
            cases.append(dict(raw_hash=raw['raw_hash'],variant=raw['variant'],messages=len(rows),references=len(expected)))
            print(json.dumps(dict(raw=index+1,total=40,failures=counts['failures']),ensure_ascii=False),flush=True)
    after = fingerprint(conn)
    check(before==after,'frozen_source_unchanged')
    report = dict(version='known-id-recall-v1',status='passed' if not counts['failures'] else 'failed',
        source_sha256=before,source_unchanged=before==after,model_calls=0,elapsed_seconds=round(time.time()-start,2),
        counts=dict(counts),failures=failures,cases=cases,
        code_sha256={str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest() for p in
            [ROOT/'agent/core/storage/sqlite/memory_retrieval.py',ROOT/'agent/core/memory/tools.py',
             ROOT/'agent/core/perception/perception_admission.py',ROOT/'agent/types/prompt.py',
             ROOT/'agent/types/memory/retrieval.py',ROOT/'scripts/golden_eval.py',Path(__file__)]})
    output.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({k:v for k,v in report.items() if k not in ('cases','code_sha256')},ensure_ascii=False),flush=True)
    return 0 if report['status']=='passed' else 1


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database',type=Path,default=ROOT/'data/evals/complex-300k-v2-final-answer.db')
    parser.add_argument('--output',type=Path,default=ROOT/'data/evals/known-id-recall-v1.json')
    args=parser.parse_args()
    raise SystemExit(verify(args.database,args.output))
