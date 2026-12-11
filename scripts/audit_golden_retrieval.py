"""用真实模拟工具离线审计可达性；查询词只取自题目，不调用模型。"""
from __future__ import annotations

import json
import re
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'scripts'))
from golden_eval import EvalStore, FixtureTool, load_case
from diagnose_golden_tools import PARENT


def audit(store):
    with store.db() as db:
        tasks = [dict(row) for row in db.execute(
            "SELECT * FROM eval_tasks WHERE run_id=? AND condition='compressed' ORDER BY question_id,variant", (PARENT,))]
    cases = []
    path_probes = []
    human_only = []
    for task in tasks:
        question, cp, rows = load_case(store, task)
        indexed = {r['message_id']: r for r in rows}
        marker_fact = next((f for f in question['required_facts']
                           if f['id'] in ('v31_domain_case', 'v31_isolated_failure_case')), None)
        if marker_fact:
            match = next((re.search(p, question['text'], re.I) for p in marker_fact['any_of']
                          if re.search(p, question['text'], re.I)), None)
            if match is None:
                raise ValueError('问题中没有可直接复制的目标ID：' + question['question_id'])
            query = match.group()
            search = FixtureTool('memory_search', rows, cp.get('environment', {})).execute({'query': query}, context=None)
            refs = re.findall(r'(?m)^(tool:[^\s]+) message_id=', search.text)
            target_refs = {'tool:' + indexed[mid]['tool_call_id'] for mid in marker_fact['evidence_message_ids']
                           if mid in indexed and indexed[mid]['role'] == 'tool' and query in indexed[mid]['content']}
            target_ranks = [i + 1 for i, ref in enumerate(refs) if ref in target_refs]
            first_read = FixtureTool('memory_read', rows, cp.get('environment', {})).execute(
                {'reference': refs[0]}, context=None) if refs else None
            cases.append(dict(question_id=task['question_id'], variant=task['variant'], query=query,
                target_ranks=target_ranks, top1=bool(target_ranks and target_ranks[0] == 1),
                top5=bool(target_ranks), snippet_contains_target=query in search.text,
                top1_default_read_contains_target=bool(first_read and first_read.ok and query in first_read.text)))
        for fact in question['required_facts']:
            # 只统计黄金标注来源的覆盖，不能据此断言其他消息没有同义信息。
            supported = [indexed[mid] for mid in fact['evidence_message_ids'] if mid in indexed]
            if supported and all(row['role'] != 'tool' for row in supported):
                human_only.append(dict(question_id=task['question_id'], variant=task['variant'], fact_id=fact['id'],
                    evidence_message_ids=[row['message_id'] for row in supported],
                    roles=sorted({row['role'] for row in supported})))

        with store.db() as db:
            starts = [json.loads(row[0]) for row in db.execute(
                "SELECT data_json FROM eval_events WHERE task_id=? AND type='tool_call_start'", (task['task_id'],))]
            # 对照组使用同一checkpoint环境；把另一条件请求也纳入工具寻址审计。
            paired = db.execute("SELECT task_id FROM eval_tasks WHERE run_id=? AND question_id=? AND variant=? AND condition='raw'",
                (PARENT, task['question_id'], task['variant'])).fetchone()
            if paired:
                starts += [json.loads(row[0]) for row in db.execute(
                    "SELECT data_json FROM eval_events WHERE task_id=? AND type='tool_call_start'", (paired[0],))]
        files = cp.get('environment', {}).get('files', {})
        for start in starts:
            args = start['arguments']
            path = args.get('file_path') if start['name'] == 'read_file' else None
            command = args.get('command', '')
            if start['name'] == 'bash' and command.startswith('python inspect_fixture.py '):
                path = command[len('python inspect_fixture.py '):].strip().strip('\"\'')
            if path and path not in files:
                basename = path.replace('\\', '/').split('/')[-1]
                candidates = [key for key in files if key.replace('\\', '/').split('/')[-1] == basename]
                path_probes.append(dict(question_id=task['question_id'], variant=task['variant'], requested=path,
                    same_basename_candidates=candidates, unique_basename_candidate=len(candidates) == 1))
    summary = dict(inputs=len(tasks), question_literal_id_queries=len(cases),
        target_top1=sum(c['top1'] for c in cases), target_top5=sum(c['top5'] for c in cases),
        snippet_contains_target=sum(c['snippet_contains_target'] for c in cases),
        top1_default_read_contains_target=sum(c['top1_default_read_contains_target'] for c in cases),
        annotated_facts_without_tool_source=len(human_only),
        questions_with_non_tool_only_facts=len({(f['question_id'], f['variant']) for f in human_only}),
        bad_file_paths=len(path_probes),
        bad_file_paths_with_unique_basename=sum(p['unique_basename_candidate'] for p in path_probes),
        bad_file_paths_without_basename=sum(not p['same_basename_candidates'] for p in path_probes))
    return dict(parent=PARENT, summary=summary, cases=cases, non_tool_only_facts=human_only, path_probes=path_probes,
        caveats=['精确ID复制自题目；只验证工具可达，不代表模型实际会选择此路线。',
                 '同名文件候选仅用于诊断，没有归一化路径或执行修复。',
                 '无工具来源统计针对黄金标注，不证明原文其他位置没有同义证据。'])


if __name__ == '__main__':
    value = audit(EvalStore())
    path = ROOT / 'data/evals/golden-retrieval-audit-20261015.json'
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(value['summary'], ensure_ascii=False))
