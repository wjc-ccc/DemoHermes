"""纯数据浏览接口，只读取原文与黄金题，不包含模块执行或评分。"""
from __future__ import annotations

import json
import re
import sqlite3
import zlib
from collections import Counter
from contextlib import contextmanager
from pathlib import Path


class DataNotFound(LookupError):
    pass


def _run_label(run_id):
    ablation = re.fullmatch(r'golden-ablation-\d{8}-v(\d+)', run_id)
    if ablation:
        return f'原始 v{ablation.group(1)}'
    replay = re.fullmatch(r'golden-jev-replay-\d{8}-v(\d+)', run_id)
    if replay:
        return f'JEV 版本{replay.group(1)}'
    return run_id


class GoldenData:
    def __init__(self, database):
        self.database = Path(database).resolve()

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.database.as_uri() + '?mode=ro', uri=True)
        try:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA query_only=ON')
            yield db
        finally:
            db.close()

    def overview(self):
        with self.connection() as db:
            dataset = db.execute('SELECT * FROM dataset').fetchone()
            scenarios = [dict(row) for row in db.execute('''
                SELECT scenario_id,category,title,version,
                  (SELECT COUNT(*) FROM questions q WHERE q.scenario_id=s.scenario_id) question_count
                FROM scenarios s ORDER BY rowid''')]
            counts = {table: db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
                      for table in ('scenarios', 'raw_versions', 'questions', 'checkpoints')}
        categories = [dict(name=name, scenes=count) for name, count in Counter(s['category'] for s in scenarios).items()]
        return dict(dataset=dict(dataset), counts=counts, categories=categories, scenarios=scenarios)

    def scenario(self, scenario_id, variant='long', checkpoint_id=None, offset=0):
        if variant not in ('long', 'short'):
            raise ValueError('上下文版本无效')
        offset = int(offset)
        if offset < 0:
            raise ValueError('消息页码无效')
        with self.connection() as db:
            scene = db.execute('SELECT * FROM scenarios WHERE scenario_id=?', (scenario_id,)).fetchone()
            raw = db.execute('SELECT * FROM raw_versions WHERE scenario_id=? AND variant=?', (scenario_id, variant)).fetchone()
            if scene is None or raw is None:
                raise DataNotFound('场景不存在')
            checkpoints = [dict(c) for c in db.execute('SELECT checkpoint_id,ordinal,end_message_id,end_seq FROM checkpoints WHERE raw_hash=? ORDER BY ordinal', (raw['raw_hash'],))]
            checkpoint = next((c for c in checkpoints if c['checkpoint_id'] == (checkpoint_id or checkpoints[-1]['checkpoint_id'])), None)
            if checkpoint is None:
                raise DataNotFound('检查点不存在')
            messages = []
            for row in db.execute('SELECT message_json FROM messages WHERE raw_hash=? AND seq<=? ORDER BY seq LIMIT 25 OFFSET ?', (raw['raw_hash'], checkpoint['end_seq'], offset)):
                message = json.loads(row[0])
                content = message.get('content')
                preview = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
                messages.append(dict(message_id=message['message_id'], seq=message['seq'], role=message['role'],
                                     turn_id=message['turn_id'], created_at=message.get('created_at'),
                                     preview=preview[:500], tool_calls=message.get('tool_calls', []),
                                     tool_call_id=message.get('tool_call_id')))
            total = db.execute('SELECT COUNT(*) FROM messages WHERE raw_hash=? AND seq<=?', (raw['raw_hash'], checkpoint['end_seq'])).fetchone()[0]
            questions = [json.loads(row[0]) for row in db.execute('SELECT q.question_json FROM questions q JOIN question_inputs i USING(question_id) WHERE i.raw_hash=? AND i.checkpoint_id=? ORDER BY q.question_id', (raw['raw_hash'], checkpoint['checkpoint_id']))]
        return dict(scenario=dict(scene), raw=dict(raw), checkpoints=checkpoints, checkpoint=checkpoint,
                    questions=questions, messages=messages, offset=offset, total=total,
                    next_offset=offset + 25 if offset + 25 < total else None)

    def message(self, raw_hash, message_id, checkpoint_id):
        with self.connection() as db:
            row = db.execute('''SELECT m.message_json FROM messages m
                JOIN checkpoints c ON c.raw_hash=m.raw_hash
                WHERE m.raw_hash=? AND m.message_id=? AND c.checkpoint_id=? AND m.seq<=c.end_seq''',
                (raw_hash, message_id, checkpoint_id)).fetchone()
        if row is None:
            raise DataNotFound('该检查点中没有这条消息')
        return dict(message=json.loads(row[0]))

    def evaluation(self, run_id=None):
        with self.connection() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='eval_runs'").fetchone():
                return dict(run=None, groups=[], calls=[], tasks=[], paired=[], runs=[])
            runs = []
            for row in db.execute("SELECT run_id,status,stop_reason,created_at FROM eval_runs WHERE status!='preflight_failed' ORDER BY created_at"):
                item = dict(row)
                item['label'] = _run_label(item['run_id'])
                runs.append(item)
            if run_id:
                run = next((item for item in runs if item['run_id'] == run_id), None)
                if run is None:
                    raise DataNotFound('评测不存在')
            else:
                run = runs[-1] if runs else None
            if run is None:
                return dict(run=None, groups=[], calls=[], tasks=[], paired=[], runs=runs)
            run_id = run['run_id']
            groups = [dict(r) for r in db.execute('''SELECT t.variant,t.condition,COUNT(*) planned,
                SUM(t.status='answered') answered,SUM(t.status='failed') failed,SUM(t.status='running') running,
                SUM(s.correct=1) correct,SUM(s.correct=0) incorrect,
                SUM(t.status IN ('answered','failed') AND s.correct IS NULL) unknown
                FROM eval_tasks t LEFT JOIN eval_scores s USING(task_id)
                WHERE t.run_id=? GROUP BY t.variant,t.condition''', (run_id,))]
            calls = [dict(r) for r in db.execute('''SELECT t.variant,t.condition,c.purpose,COUNT(*) calls,
                SUM(c.input_tokens) input_tokens,SUM(c.output_tokens) output_tokens,
                SUM(c.input_tokens IS NULL) missing_input_usage,SUM(c.status='running') running
                FROM eval_calls c JOIN eval_tasks t USING(task_id) WHERE t.run_id=? GROUP BY t.variant,t.condition,c.purpose''', (run_id,))]
            tasks = [dict(r) for r in db.execute('''SELECT t.task_id,t.question_id,t.variant,t.condition,t.status,t.error,
                s.status score_status,s.correct FROM eval_tasks t LEFT JOIN eval_scores s USING(task_id)
                WHERE t.run_id=? ORDER BY t.rowid''', (run_id,))]
            input_by_task = {r['task_id']:r['tokens'] for r in db.execute('''SELECT c.task_id,
                CASE WHEN SUM(c.input_tokens IS NULL)=0 THEN SUM(c.input_tokens) ELSE NULL END tokens
                FROM eval_calls c JOIN eval_tasks t USING(task_id) WHERE t.run_id=? AND c.purpose='main' GROUP BY c.task_id''',(run_id,))}
        index = {(t['question_id'],t['variant'],t['condition']):t for t in tasks if t['status'] in ('answered','failed')}
        paired = []
        for variant in ('long','short'):
            pairs = []
            for task in index.values():
                if task['variant']!=variant or task['condition']!='raw':
                    continue
                other = index.get((task['question_id'],variant,'compressed'))
                if other:
                    pairs.append((task,other))
            measurable = [(input_by_task.get(a['task_id']),input_by_task.get(b['task_id'])) for a,b in pairs]
            measurable = [(a,b) for a,b in measurable if a is not None and b is not None]
            before,after = sum(a for a,b in measurable),sum(b for a,b in measurable)
            paired.append(dict(variant=variant,pairs=len(pairs),measurable_pairs=len(measurable),
                raw_input_tokens=before,compressed_input_tokens=after,input_saving=1-after/before if before else None))
        return dict(run=dict(run), groups=groups, calls=calls, tasks=tasks, paired=paired, runs=runs)

    def eval_answer(self, task_id):
        with self.connection() as db:
            task = db.execute('SELECT * FROM eval_tasks WHERE task_id=?', (task_id,)).fetchone()
            if task is None:
                raise DataNotFound('回答不存在')
            scores = [dict(r) for r in db.execute('SELECT * FROM eval_scores WHERE task_id=?', (task_id,))]
            decisions = [dict(iteration=r['iteration'],message_id=r['message_id'],verdict=json.loads(r['verdict_json']))
                         for r in db.execute('SELECT * FROM eval_jev_decisions WHERE task_id=? ORDER BY iteration,message_id', (task_id,))]
            calls = [dict(r) for r in db.execute('''SELECT call_id,purpose,provider,model,request_z,response_json,usage_json,input_tokens,
                output_tokens,status,error,started_at,finished_at FROM eval_calls WHERE task_id=? ORDER BY started_at''', (task_id,))]
            builds = [dict(iteration=r['iteration'], messages=json.loads(zlib.decompress(r['messages_z'])),
                           records=json.loads(r['records_json']), metrics=json.loads(r['metrics_json']),
                           anchor=json.loads(r['anchor_json']) if r['anchor_json'] else None)
                      for r in db.execute('SELECT iteration,messages_z,records_json,metrics_json,anchor_json FROM eval_builds WHERE task_id=? ORDER BY iteration', (task_id,))]
        for call in calls:
            call['request'] = json.loads(zlib.decompress(call.pop('request_z')))
            call['response'] = json.loads(call['response_json']) if call['response_json'] else None
            call['usage'] = json.loads(call['usage_json']) if call['usage_json'] else None
        return dict(task=dict(task),scores=scores,decisions=decisions,calls=calls,builds=builds)
