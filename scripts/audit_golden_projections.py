"""检查首次组装的目标消息投影；不把局部ID丢失当作整题失败。"""
from __future__ import annotations

import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'scripts'))
from golden_eval import EvalStore, load_case, unpack
from diagnose_golden_tools import PARENT


def audit(store):
    with store.db() as db:
        tasks = [dict(row) for row in db.execute(
            "SELECT * FROM eval_tasks WHERE run_id=? AND condition='compressed'", (PARENT,))]
    summary = defaultdict(Counter)
    losses = []
    trajectories = []
    for task in tasks:
        q, cp, rows = load_case(store, task)
        with store.db() as db:
            builds = db.execute('SELECT * FROM eval_builds WHERE task_id=? ORDER BY iteration', (task['task_id'],)).fetchall()
        build = builds[0]
        metrics = json.loads(build['metrics_json'])
        count = summary[task['variant']]
        count['inputs'] += 1
        for key in ('admission_judged_count', 'admission_trimmed_count', 'anchor_builder_attempts', 'admission_judge_failures'):
            count[key] += metrics[key]
        count['inputs_with_judge_failure_any_iteration'] += any(json.loads(b['metrics_json'])['admission_judge_failures'] > 0 for b in builds)
        fact = next((f for f in q['required_facts'] if f['id'] in ('v31_domain_case', 'v31_isolated_failure_case')), None)
        if fact is None:
            continue
        marker = next(re.search(p, q['text'], re.I).group() for p in fact['any_of'] if re.search(p, q['text'], re.I))
        source = next(r for r in rows if r['message_id'] in fact['evidence_message_ids'] and marker in r['content'])
        projected = next((m for m in unpack(build['messages_z'])
            if m.get('role') == 'tool' and m.get('tool_call_id') == source['tool_call_id']), {})
        count['target_inputs'] += 1
        count['target_literal_removed'] += marker not in projected.get('content', '')
        if marker not in projected.get('content', ''):
            losses.append(dict(question_id=task['question_id'], variant=task['variant'], message_id=source['message_id'],
                chars=len(source['content']), projected_chars=len(projected.get('content', '')), target_offset=source['content'].find(marker)))
        stages = []
        for current in builds:
            messages = unpack(current['messages_z'])
            projection = next((m for m in messages if m.get('role') == 'tool'
                and m.get('tool_call_id') == source['tool_call_id']), {})
            stages.append(dict(iteration=current['iteration'], source_target_present=marker in projection.get('content', ''),
                any_tool_target_present=any(marker in m.get('content', '') for m in messages if m.get('role') == 'tool')))
        count['target_literal_removed_final'] += not stages[-1]['source_target_present']
        count['target_literal_available_in_tool_final'] += stages[-1]['any_tool_target_present']
        count['target_lost_later'] += stages[0]['source_target_present'] and any(not s['source_target_present'] for s in stages[1:])
        trajectories.append(dict(question_id=task['question_id'], variant=task['variant'], stages=stages))
    return dict(parent=PARENT, summary={k: dict(v) for k, v in summary.items()}, target_losses=losses,
        trajectories=trajectories,
        caveat='仅检查目标来源工具消息中的批次ID，不代表整份上下文的事实召回或因果失败率。')


if __name__ == '__main__':
    value = audit(EvalStore())
    (ROOT / 'data/evals/golden-projection-audit-20261015.json').write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(value['summary'], ensure_ascii=False))
