"""只读汇总真实 Agent 探针；不调用模型，不把关键词检查当作正确率。"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent.types.perception.trace import normalized_usage


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', type=Path, default=ROOT/'data/diagnostics/agent-live-20261015-v4')
    args = parser.parse_args()
    directory = args.directory.resolve()
    result = json.loads((directory/'result.json').read_text(encoding='utf-8'))
    db = sqlite3.connect((directory/'runtime/agent.db').as_uri()+'?mode=ro', uri=True)
    calls, usage, schema_errors, pairing_errors = [], {}, [], []
    try:
        from jsonschema import Draft202012Validator
    except ImportError:
        Draft202012Validator = None
    for identity, purpose, request_raw, response_raw, error in db.execute(
            'SELECT id,purpose,request_json,response_json,error FROM probe_calls ORDER BY id'):
        request, response = json.loads(request_raw), json.loads(response_raw)
        incoming, outgoing = normalized_usage((response or {}).get('usage') or {})
        record = dict(id=identity, purpose=purpose, input_tokens=incoming, output_tokens=outgoing, error=error)
        calls.append(record)
        group = usage.setdefault(purpose, dict(calls=0, known_input_tokens=0, known_output_tokens=0,
                                               missing_input_usage=0, missing_output_usage=0))
        group['calls'] += 1
        group['known_input_tokens'] += incoming if incoming is not None else 0
        group['known_output_tokens'] += outgoing if outgoing is not None else 0
        group['missing_input_usage'] += incoming is None
        group['missing_output_usage'] += outgoing is None
        if purpose != 'main':
            continue
        schemas = {t['function']['name']:t['function']['parameters'] for t in request['tools'] or []}
        for tool in (response or {}).get('tool_calls', []):
            if tool['name'] not in schemas:
                schema_errors.append(dict(call=identity, error='未注册工具', name=tool['name']))
            elif Draft202012Validator is not None:
                schema_errors.extend(dict(call=identity, name=tool['name'], error=e.message)
                                     for e in Draft202012Validator(schemas[tool['name']]).iter_errors(tool['arguments']))
        requested, returned = set(), set()
        for message in request['messages']:
            requested.update(t['id'] for t in message.get('tool_calls', []))
            if message['role'] == 'tool':
                returned.add(message['tool_call_id'])
        if requested != returned:
            pairing_errors.append(dict(call=identity, missing_results=sorted(requested-returned),
                                       orphan_results=sorted(returned-requested)))

    turns = [dict(profile=p, reply=json.loads(r), checks=json.loads(c))
             for p,r,c in db.execute('SELECT profile,reply_json,checks_json FROM probe_turns ORDER BY id')]
    messages = {r['message_id']:r for (raw,) in db.execute('SELECT message_json FROM messages')
                for r in [json.loads(raw)]}
    anchors, verdicts = [], []
    for session in result['sessions']:
        verdicts.extend(session.get('context_verdicts', {}).values())
        anchor = session.get('context_anchor')
        if anchor:
            evidence = [identity for slot in ('intent','changes','decisions','next_steps','excluded')
                        for fact in anchor[slot] for identity in fact['source_message_ids']]
            anchors.append(dict(anchor=anchor, evidence_visible=all(identity in messages and
                messages[identity]['seq_id']<=anchor['covered_end_seq'] for identity in evidence)))
    builds = [build for (raw,) in db.execute('SELECT turn_json FROM turns')
              for build in (json.loads(raw).get('perception_trace') or {}).get('builds', [])]
    last = builds[-1]
    tools = result['tools']
    jobs = result['jobs']
    source = Path(result['manifest']['continued_from'])/'runtime/agent.db'
    old = sqlite3.connect(source.resolve().as_uri()+'?mode=ro', uri=True)
    old_messages = dict(old.execute('SELECT message_id,message_json FROM messages'))
    current_messages = dict(db.execute('SELECT message_id,message_json FROM messages'))
    unchanged = all(current_messages.get(k)==v for k,v in old_messages.items())
    old.close()
    report = dict(database=str(directory/'runtime/agent.db'), actual_calls=calls, usage=usage,
        conversations=len(turns), completed_conversations=sum(not t['reply']['metadata'].get('error') for t in turns),
        preserved_failed_conversations=[dict(profile=t['profile'],error=t['reply']['metadata'].get('error'))
            for t in turns if t['reply']['metadata'].get('error')],
        tools=dict(count=len(tools), status_counts=dict(Counter(t['status'] for t in tools)),
            by_name=dict(Counter(t['tool_name'] for t in tools)),
            failed=[dict(name=t['tool_name'], arguments=t['arguments'], error=t.get('error'))
                    for t in tools if t['status']=='error']),
        argument_schema_checked=Draft202012Validator is not None, schema_errors=schema_errors,
        tool_protocol_pairing_errors=pairing_errors, prior_raw_messages_unchanged=unchanged,
        jev_verdicts=verdicts, anchors=anchors, latest_context_metrics=last.get('metrics'),
        cards=result['cards'], memory_jobs=jobs,
        scope='有指导的真实工具集成小样本；不是黄金题库准确率或大规模消融。',
        findings=[
            dict(name='PowerShell命令错误误报成功',state='已修复并通过真实工具回归'),
            dict(name='软触发Anchor缺少模型输出预算',state='已修复，补测created，覆盖4轮'),
            dict(name='大工具结果挤满当前回合',state='保留32K失败，98K预算续跑；没有修复通用工具结果分页预算'),
            dict(name='profile卡未被技术背景查询命中',state='新会话改从历史回复作答，不能视为profile卡召回成功'),
            dict(name='普通单次失败被构建为经验卡',state='带有只验证一次和根因未知限制，但复用价值仍值得人工审查'),
            dict(name='后台提炼调用量',state='实际20次提取/准入调用；3个后续作业因测试上限终止，不是API执行异常'),
            dict(name='未经验证的故障因果',state='Anchor与终答包含配置未批准/保留期不符，但verify.py实际只校验retention_days；批准状态的因果推断无证据')])
    db.close()
    (directory/'audit.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({k:report[k] for k in ('usage','conversations','completed_conversations',
        'preserved_failed_conversations','tools','argument_schema_checked','schema_errors',
        'tool_protocol_pairing_errors','prior_raw_messages_unchanged','latest_context_metrics')}, ensure_ascii=False))


if __name__ == '__main__':
    main()
