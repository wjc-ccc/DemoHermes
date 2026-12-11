"""黄金消融的关键不变量，不调用任何远程模型。"""
import json
import sqlite3
import threading

import httpx
import pytest

from scripts.golden_eval import (EvalStore, FixtureTool, SavedJudge, SavedModel,
    make_session, rule_score, validate_semantic, unpack)
from scripts.run_golden_ablation import protocol_check
from agent.core.perception.perception_engine import PerceptionBuilder
from agent.types.model import ModelResponse
from agent.types.perception.admission import AdmissionPolicy
from agent.types.perception.judge import ContextJudgeRequest


def store_fixture(tmp_path):
    path = tmp_path/'eval.db'
    db = sqlite3.connect(path)
    db.executescript('CREATE TABLE questions(question_id TEXT PRIMARY KEY); CREATE TABLE raw_versions(raw_hash TEXT PRIMARY KEY);')
    db.close()
    store = EvalStore(path)
    store.initialize()
    with store.db() as db:
        db.execute("INSERT INTO questions VALUES('q')")
        db.execute("INSERT INTO raw_versions VALUES('r')")
        db.execute("INSERT INTO eval_runs VALUES('run','fp','{}','running',NULL,0,NULL)")
        db.execute("INSERT INTO eval_tasks(task_id,run_id,question_id,raw_hash,variant,condition,status) VALUES('t','run','q','r','long','compressed','running')")
    return store


def test_main_forces_real_none_and_preserves_missing_usage(tmp_path):
    store = store_fixture(tmp_path)
    model = SavedModel(store, 't', threading.Event())
    class Delegate:
        def __init__(self):
            self.kwargs = []
        def chat(self, messages, tools=None, **kwargs):
            self.kwargs.append(kwargs)
            return ModelResponse(text='answer', finish_reason='stop', raw={'content':[]})
    model.delegate = delegate = Delegate()
    for _ in range(3):
        model.chat([{'role':'user','content':'question'}], tools=[])
    assert 'tool_choice' not in delegate.kwargs[1]
    assert delegate.kwargs[2]['tool_choice'] == {'type':'none'}
    with store.db() as db:
        calls = list(db.execute('SELECT * FROM eval_calls ORDER BY started_at'))
    assert len(calls) == 3
    assert all(c['input_tokens'] is None and c['output_tokens'] is None for c in calls)
    assert unpack(calls[-1]['request_z'])['options']['tool_choice'] == {'type':'none'}
    assert unpack(calls[-1]['request_z'])['tools'] is None
    assert '工具调用次数已用尽' in unpack(calls[-1]['request_z'])['messages'][-1]['content']


def test_real_judge_parser_and_recorded_raw_output(tmp_path):
    store = store_fixture(tmp_path)
    from agent.core import provider
    original = provider.JEVMODEL_API_KEY
    provider.JEVMODEL_API_KEY = 'test-only'
    try:
        judge = SavedJudge(store, 't', threading.Event())
    finally:
        provider.JEVMODEL_API_KEY = original
    judge._client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200,
        json={'answers': {'i1': {'k1': {'choice':'log','probabilities': {'log':0.9}}, 'n1':0.25}}})))
    result = judge.judge([ContextJudgeRequest(item_id='m',goal='goal',call='bash',result_text='output',result_chars=4000,age_turns=3,calls_since=2)])[0]
    assert result.kind == 'log' and result.still_needed == 0.25
    with store.db() as db:
        call = db.execute('SELECT * FROM eval_calls').fetchone()
    assert json.loads(call['response_json'])['answers']['i1']['n1'] == 0.25
    assert unpack(call['request_z'])['state']['goal'] == 'goal'
    assert call['usage_json'] is None


def test_raw_mapping_pairing_and_visible_only_tools():
    rows = [dict(message_id='u',role='user',content='do it',turn_id='one'),
        dict(message_id='a',role='assistant',content='',turn_id='one',tool_calls=[dict(id='c',name='bash',arguments={'command':'python project.py'})]),
        dict(message_id='r',role='tool',content='FileNotFoundError',is_error=True,tool_call_id='c',turn_id='one')]
    session = make_session(rows, 'case')
    assert session.messages[-1].tool_call_id == 'c'
    assert session.tool_calls[0].status == 'error'
    result = PerceptionBuilder(admission_policy=AdmissionPolicy(mode='off')).build(session)
    protocol_check(result.messages)
    assert rows[-1]['content'] == 'FileNotFoundError'
    read = FixtureTool('memory_read', rows, {})
    assert not read.execute({'reference':'tool:future'}, context=None).ok
    assert read.execute({'reference':'tool:c'}, context=None).readback_reference == 'tool:c'
    with pytest.raises(ValueError):
        protocol_check([{'role':'tool','tool_call_id':'future'}])


def test_score_requires_every_fact_and_exact_answer_quotes():
    q = {'required_facts':[{'id':'f','any_of':['settings.json']}], 'forbidden_claims':[]}
    answer = 'settings.json exists'
    assert rule_score(q, answer)['facts']['f']
    assert validate_semantic(q, answer, dict(facts=[dict(id='f',status='contradicted',quote='exists')],material_error=False,forbidden_asserted=False)) == ('known',0)
    with pytest.raises(ValueError):
        validate_semantic(q, answer, dict(facts=[dict(id='f',status='present',quote='invented')],material_error=False,forbidden_asserted=False))
    assert validate_semantic(q, answer, dict(facts=[dict(id='f',status='uncertain',quote='')],material_error=None,forbidden_asserted=False)) == ('unknown',None)
    assert validate_semantic(q, '没有 `settings.json`', dict(facts=[dict(id='f',status='present',quote='没有 settings.json')],material_error=False,forbidden_asserted=False)) == ('known',1)


def test_fixture_uses_formal_file_path_parameter():
    environment = {'files':{'evidence/a.py':'one\ntwo'}}
    tool = FixtureTool('read_file', [], environment)
    assert tool.parameters['required'] == ['file_path']
    result = tool.execute({'file_path':'evidence/a.py','offset':2},context=None)
    assert result.ok and '0002\ttwo' in result.text and '0001' not in result.text
    assert not tool.execute({'file_path':'future.py'},context=None).ok
    inspector = FixtureTool('bash', [], environment)
    assert inspector.execute({'command':'python inspect_fixture.py evidence/a.py'},context=None).ok


def test_known_scores_are_immutable(tmp_path):
    store = store_fixture(tmp_path)
    store.save_score('t', 'unknown', None, {})
    store.save_score('t', 'known', 1, {}, {'facts': []})
    store.save_score('t', 'known', 0, {}, {'facts': []})
    with store.db() as db:
        assert db.execute('SELECT correct FROM eval_scores').fetchone()[0] == 1
