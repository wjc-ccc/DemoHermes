"""汇总已完成的盲审并绑定逐项证据复查；不会调用模型或修改原评分。"""
from __future__ import annotations

import hashlib
import json
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'scripts'))
from golden_eval import EvalStore, digest, dumps
from run_golden_ablation import source_fingerprint

PARENT = 'golden-ablation-20261015-v3'
REVIEW = 'golden-cheap-review-20261015-v1'


def summarize(store):
    audit_path = ROOT / 'data/evals' / (REVIEW + '-evidence-audit.json')
    audit = json.loads(audit_path.read_text(encoding='utf-8'))
    annotations = {(a['question_id'], a['variant'], a['condition']): a for a in audit['entries']}
    if len(annotations) != len(audit['entries']):
        raise ValueError('证据复查重复项')
    with store.db() as db:
        parent_config = json.loads(db.execute('SELECT config_json FROM eval_runs WHERE run_id=?', (PARENT,)).fetchone()[0])
        run = dict(db.execute('SELECT * FROM eval_review_runs WHERE review_id=?', (REVIEW,)).fetchone())
        config = json.loads(run['config_json'])
        tasks = [dict(row) for row in db.execute('''SELECT t.*,s.correct original_correct
            FROM eval_tasks t JOIN eval_scores s ON s.task_id=t.task_id AND s.version=?
            WHERE t.run_id=? ORDER BY t.rowid''', (parent_config['scorer'], PARENT))]
        pairs = [dict(row) for row in db.execute('SELECT * FROM eval_pair_reviews WHERE review_id=? ORDER BY rowid', (REVIEW,))]
    assert source_fingerprint(store) == config['source_sha256'], '原始题库指纹变化'
    assert digest([(t['task_id'], t['answer'], t['original_correct']) for t in tasks]) == config['source_answers_sha256'], '原答案或评分变化'
    assert hashlib.sha256((ROOT / 'scripts/review_golden_answers.py').read_bytes()).hexdigest() == config['script_sha256'], '付费复核代码变化'
    assert run['status'] == 'completed' and len(pairs) == 75 and all(p['status'] == 'completed' for p in pairs)
    indexed = {t['task_id']: t for t in tasks}
    output = []
    transitions = Counter()
    paired = Counter()
    for pair in pairs:
        review = json.loads(pair['result_json'])
        labels = {}
        for label, column in (('A', 'task_a'), ('B', 'task_b')):
            task = indexed[pair[column]]
            old, cheap = task['original_correct'], review[label]['correct']
            key = (task['question_id'], task['variant'], task['condition'])
            note = annotations.get(key)
            final = note['correct'] if note else cheap
            transitions[f'{old}->{cheap}'] += 1
            labels[task['condition']] = (cheap, final)
            output.append(dict(task_id=task['task_id'], question_id=key[0], variant=key[1], condition=key[2],
                answer_sha256=hashlib.sha256(task['answer'].encode()).hexdigest(), original_correct=old,
                cheap_correct=cheap, evidence_audit_correct=note['correct'] if note else None,
                evidence_audited=note is not None, combined_label=final,
                reason=note['reason'] if note else review[label]['reason']))
        for mode, idx in (('cheap', 0), ('combined', 1)):
            raw, compressed = labels['raw'][idx], labels['compressed'][idx]
            status = 'both_correct' if raw and compressed else 'raw_only' if raw else 'compressed_only' if compressed else 'neither'
            paired[(pair['variant'], mode, status)] += 1
    reviewed_ids = {o['task_id'] for o in output}
    assert {t['task_id'] for t in tasks if t['original_correct'] != 1} <= reviewed_ids, '遗漏原错误/未知'
    assert set(annotations) <= {(o['question_id'], o['variant'], o['condition']) for o in output}
    with store.db() as db:
        db.execute('''CREATE TABLE IF NOT EXISTS eval_evidence_audits(
            review_id TEXT NOT NULL,version TEXT NOT NULL,task_id TEXT NOT NULL REFERENCES eval_tasks,
            answer_sha256 TEXT NOT NULL,audit_sha256 TEXT NOT NULL,correct INTEGER NOT NULL,
            reason TEXT NOT NULL,created_at REAL NOT NULL,PRIMARY KEY(review_id,version,task_id))''')
        for item in output:
            if not item['evidence_audited']:
                continue
            values = (REVIEW, audit['version'], item['task_id'], item['answer_sha256'],
                hashlib.sha256(audit_path.read_bytes()).hexdigest(), int(item['evidence_audit_correct']), item['reason'])
            old = db.execute('SELECT review_id,version,task_id,answer_sha256,audit_sha256,correct,reason FROM eval_evidence_audits WHERE review_id=? AND version=? AND task_id=?', values[:3]).fetchone()
            if old and tuple(old) != values:
                raise ValueError('证据复查版本已存在且内容不同')
            if not old:
                db.execute('INSERT INTO eval_evidence_audits VALUES(?,?,?,?,?,?,?,?)', (*values, time.time()))
        product_usage = [dict(row) for row in db.execute('''SELECT t.variant,t.condition,c.purpose,count(*) calls,
            sum(c.input_tokens) input_tokens,sum(c.output_tokens) output_tokens,sum(c.input_tokens IS NULL) missing_input_usage
            FROM eval_calls c JOIN eval_tasks t USING(task_id) WHERE t.run_id=? GROUP BY 1,2,3''', (PARENT,))]
    known_usage = sum(p['input_tokens'] is not None and p['output_tokens'] is not None for p in pairs)
    target = [o for o in output if o['original_correct'] != 1]
    counts = lambda items, field: dict(Counter(str(o[field]) for o in items))
    summary = dict(parent=PARENT, review_id=REVIEW, review_status=run['status'], pairs=len(pairs), answers=len(output),
        original_bad_or_unknown=len(target), correct_counterparts=len(output)-len(target),
        original_noncorrect_breakdown=counts(target, 'original_correct'),
        cheap_all=counts(output, 'cheap_correct'), cheap_targets=counts(target, 'cheap_correct'),
        cheap_transitions=dict(transitions), evidence_audited=sum(o['evidence_audited'] for o in output),
        evidence_disagreements=sum(o['evidence_audited'] and o['cheap_correct'] != o['evidence_audit_correct'] for o in output),
        combined_all=counts(output, 'combined_label'), combined_targets=counts(target, 'combined_label'),
        paired=[dict(variant=k[0], labels=k[1], outcome=k[2], count=v) for k,v in sorted(paired.items())],
        review_usage=dict(known_pairs=known_usage, missing_pairs=len(pairs)-known_usage,
            input_tokens=sum(p['input_tokens'] for p in pairs if p['input_tokens'] is not None),
            output_tokens=sum(p['output_tokens'] for p in pairs if p['output_tokens'] is not None)),
        checks=dict(source_unchanged=True, answers_and_original_scores_unchanged=True, paid_script_unchanged=True, targets_complete=True),
        caveats=['150份是按原失败选中的配对复核子集，不能代表全240份正确率。',
                 'combined只替换39份逐项核对标签，其余仍是便宜模型判定，不是全量人工真值。',
                 '证据复查按高风险分歧选取，不能由20/39推算裁判总体错误率。'])
    report = dict(summary=summary, product_usage=product_usage, answers=output)
    (ROOT / 'data/evals' / (REVIEW + '-summary.json')).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    return summary


if __name__ == '__main__':
    print(dumps(summarize(EvalStore())))
