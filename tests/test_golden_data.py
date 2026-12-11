"""只读页面不能写库，也不能通过检查点读取未来消息。"""
import hashlib
import json
import sqlite3
import threading
from urllib.error import HTTPError
from urllib.request import urlopen

import pytest

from scripts.golden_data import DataNotFound, GoldenData
from scripts.serve_golden_dashboard import make_server


@pytest.fixture
def database(tmp_path):
    path = tmp_path / 'data.db'
    with sqlite3.connect(path) as db:
        db.executescript('''
        CREATE TABLE dataset(name,version,simulated);
        CREATE TABLE scenarios(scenario_id,category,title,version,provenance_json);
        CREATE TABLE raw_versions(raw_hash,scenario_id,variant,version);
        CREATE TABLE messages(raw_hash,message_id,seq,message_json);
        CREATE TABLE checkpoints(raw_hash,checkpoint_id,ordinal,end_message_id,end_seq);
        CREATE TABLE questions(question_id,scenario_id,question_json);
        CREATE TABLE question_inputs(question_id,raw_hash,checkpoint_id);
        INSERT INTO dataset VALUES ('data-only','1',1);
        INSERT INTO scenarios VALUES ('s1','调试','排查配置','1','[]');
        INSERT INTO raw_versions VALUES ('raw-1','s1','long','1');
        INSERT INTO checkpoints VALUES ('raw-1','cp1',1,'m1',0),('raw-1','cp2',2,'m2',1);
        ''')
        for seq in range(2):
            message = dict(message_id=f'm{seq+1}', seq=seq, role='user', turn_id=f't{seq}', content=f'阶段{seq}')
            db.execute('INSERT INTO messages VALUES (?,?,?,?)', ('raw-1', message['message_id'], seq, json.dumps(message)))
        question = dict(question_id='q1', text='当前状态？', reference_answer='阶段0')
        db.execute('INSERT INTO questions VALUES (?,?,?)', ('q1','s1',json.dumps(question)))
        db.execute('INSERT INTO question_inputs VALUES (?,?,?)', ('q1','raw-1','cp1'))
    return path


def test_prefix_and_question_binding(database):
    data = GoldenData(database)
    scene = data.scenario('s1', checkpoint_id='cp1')
    assert [m['message_id'] for m in scene['messages']] == ['m1']
    assert scene['questions'][0]['reference_answer'] == '阶段0'
    assert data.scenario('s1', checkpoint_id='cp2')['questions'] == []
    with pytest.raises(DataNotFound):
        data.message('raw-1', 'm2', 'cp1')
    with pytest.raises(DataNotFound):
        data.scenario('s1', checkpoint_id='missing')
    with pytest.raises(ValueError):
        data.scenario('s1', offset=-1)


def test_reader_and_http_leave_database_unchanged(database):
    before = hashlib.sha256(database.read_bytes()).hexdigest()
    data = GoldenData(database)
    with data.connection() as db, pytest.raises(sqlite3.OperationalError, match='readonly'):
        db.execute('DELETE FROM messages')
    server = make_server(database, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    address = f'http://127.0.0.1:{server.server_port}'
    try:
        with urlopen(address + '/api/overview') as response:
            overview = json.load(response)
        assert overview['counts']['scenarios'] == 1
        assert not {'runs', 'usage', 'artifacts', 'scores'} & overview.keys()
        with pytest.raises(HTTPError) as exc:
            urlopen(address + '/api/answer?answer_id=old')
        assert exc.value.code == 404
        with pytest.raises(HTTPError) as exc:
            urlopen(address + '/api/message?raw_hash=raw-1&message_id=m2&checkpoint_id=cp1')
        assert exc.value.code == 404
        with urlopen(address) as response:
            page = response.read().decode('utf-8')
        assert '仅数据 · 未运行' in page
        assert 'id="eval-run"' in page
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
    assert hashlib.sha256(database.read_bytes()).hexdigest() == before


def test_evaluation_lists_runs_and_opens_the_selected_one(tmp_path):
    path = tmp_path / 'data.db'
    with sqlite3.connect(path) as db:
        db.executescript('''
        CREATE TABLE eval_runs(run_id,status,stop_reason,created_at);
        CREATE TABLE eval_tasks(task_id,run_id,question_id,variant,condition,status,error);
        CREATE TABLE eval_scores(task_id,status,correct);
        CREATE TABLE eval_calls(task_id,purpose,input_tokens,output_tokens,status);
        INSERT INTO eval_runs VALUES
          ('golden-ablation-20261015-v3','partial',NULL,1),
          ('golden-jev-replay-20261015-v1','partial',NULL,2),
          ('broken','preflight_failed',NULL,3);
        INSERT INTO eval_tasks VALUES
          ('raw-task','golden-ablation-20261015-v3','q1','long','raw','answered',NULL),
          ('jev-task','golden-jev-replay-20261015-v1','q1','long','compressed','answered',NULL);
        INSERT INTO eval_scores VALUES ('raw-task','scored',1),('jev-task','scored',0);
        ''')
    latest = GoldenData(path).evaluation()
    assert latest['run']['run_id'] == 'golden-jev-replay-20261015-v1'
    assert [(item['run_id'], item['label']) for item in latest['runs']] == [
        ('golden-ablation-20261015-v3', '原始 v3'),
        ('golden-jev-replay-20261015-v1', 'JEV 版本1'),
    ]
    chosen = GoldenData(path).evaluation('golden-ablation-20261015-v3')
    assert chosen['run']['label'] == '原始 v3'
    assert [task['task_id'] for task in chosen['tasks']] == ['raw-task']
    assert [item['run_id'] for item in chosen['runs']] == [
        'golden-ablation-20261015-v3', 'golden-jev-replay-20261015-v1']
    with pytest.raises(DataNotFound):
        GoldenData(path).evaluation('missing')
    server = make_server(path, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    address = f'http://127.0.0.1:{server.server_port}'
    try:
        with urlopen(address + '/api/evaluation?run_id=golden-ablation-20261015-v3') as response:
            body = json.load(response)
        assert body['tasks'][0]['task_id'] == 'raw-task'
        with pytest.raises(HTTPError) as exc:
            urlopen(address + '/api/evaluation?run_id=broken')
        assert exc.value.code == 404
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
