"""Execution-level Memory evidence exercised through real storage/runtime interfaces."""
import json
import shutil
import sqlite3
import time
import httpx
import pytest
from agent.core.gateway.memory_trace_queries import read_traces, trace_detail, run_detail, source_detail, list_runs, status_options, TRACE_COLUMNS
from agent.core.gateway.trace_contract import COMMON_TRACE_COLUMNS
from agent.types.memory.review_scheduler import MemoryScheduleConfig
from agent.types.memory.experience import MemoryExperienceConfig
from agent.core.memory.memory_context_loader import MemoryContextLoader
from agent.core.memory.memory_scope import build_memory_scope, ensure_scope_dir
from agent.core.memory.memory_batch_reviewer import MemoryBatchReviewer
from agent.core.memory.memory_extractor import MemoryExtractor
from agent.core.memory.memory_review_worker import MemoryReviewWorker
from agent.core.memory.memory_reflection import MemoryReflection
from agent.core.memory.memory_experience_judge import SystemOneExperienceJudge
from agent.core.memory.memory_embedding import OpenAIEmbedding, ArkEmbedding
from agent.core.memory.memory_embedding_worker import MemoryEmbeddingWorker
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.core.storage.sqlite.memory_retrieval import MemoryRetriever
from agent.core.storage.sqlite.memory_jobs import enqueue_memory_job, attempt_run_id
from agent.core.storage.sqlite import migrations
from agent.core.storage.sqlite.errors import AuditConflictError, IntegrityError, LeaseLostError
from agent.core.storage.sqlite.catalog import CatalogError
from agent.core.memory.tools import MemoryReadTool
from agent.types.memory.trace import MemoryRun, MemoryStep
from agent.types.perception.trace import ModelCallSnapshot
from agent.types.memory.scope import IdentityScope
from agent.types.channel import SessionSource, InboundEvent
from agent.types.model import ModelResponse, ToolCallRequest
from tests.agent_fakes import ToolSet, make_agent


class _FreezeMemory:
    """测试只替换冻结入口；曝光和后台仍走 Agent 已有的空操作。"""

    def __init__(self, loader):
        self._loader = loader

    def freeze(self, scope, *, session_id, query="", persist=True):
        return self._loader.freeze(scope, session_id=session_id, query=query, persist=persist)

    def activity(self, *args, **kwargs):
        pass

    def record_exposure(self, *args, **kwargs):
        pass

    def model_key(self, model):
        return "test"

    def after_commit(self, turn):
        pass

    def on_session_end(self, session):
        pass


def _run_turn(storage, model, source, text, *, session_key, tools=None, memory=None,
              max_iterations=8, model_retries=2):
    agent = make_agent(model, tools=tools, store=storage.sessions, memory=memory,
                       max_iterations=max_iterations, model_retries=model_retries)
    return agent.run_turn(session_key, InboundEvent(text=text, source=source))
from tests.memory.minimal_fixtures import card, turn


def test_one_turn_owns_freeze_recall_retries_tools_and_historical_content(tmp_path):
    storage=RuntimeStorage.open(tmp_path/'agent.db',memory_schedule_config=MemoryScheduleConfig(automatic=False))
    source=SessionSource(channel='cli',chat_id='trace',chat_type='dm',user_id='alice')
    scope=build_memory_scope(source)
    root=tmp_path/'memory'; directory=ensure_scope_dir(root,scope)
    manual=directory/'MEMORY.md'; manual.write_text('请先说结论。',encoding='utf-8')
    for i in range(5): card(storage,scope,identity=f'c{i}')
    tools=ToolSet(); tools.register(MemoryReadTool(MemoryRetriever(storage.db)))
    class Model:
        name='test'; model_name='main'
        def __init__(self): self.requests=[]
        def chat(self,messages,**kwargs):
            self.requests.append(messages)
            if len(self.requests)==1: raise RuntimeError('transient')
            if len(self.requests)<4:
                return ModelResponse(tool_calls=[ToolCallRequest(id='reused',name='memory_read',arguments={'reference':'card:c0'})],usage={'input_tokens':20,'output_tokens':2})
            return ModelResponse(text='完成',usage={'input_tokens':30,'output_tokens':5})
    model=Model()
    context=MemoryContextLoader(root,document_registry=storage.documents,experience_retriever=MemoryRetriever(storage.db))
    result=_run_turn(storage, model, source, 'Windows pytest', session_key='trace-session', tools=tools,
                     memory=_FreezeMemory(context), model_retries=1)
    assert result.final_text=='完成' and result.persistence_error is None
    rows,total=read_traces(storage.db.path)
    assert total==len(rows)==1
    assert 'event_type' not in rows[0]
    detail=trace_detail(storage.db.path,rows[0]['trace_id'])
    assert rows[0]['document_count']==1 and rows[0]['tool_call_count']==2
    assert rows[0]['selected_count']==3
    assert 'background_status' not in rows[0] and 'background_usage' not in rows[0]
    assert 'jobs' not in detail and 'background_status' not in detail['summary']
    run=run_detail(storage.db.path,detail['runs'][0]['run_id'],rows[0]['trace_id'])
    assert [s['step_id'] for s in detail['steps']]==[s['step_id'] for s in run['steps']]
    recalls=[s for s in run['steps'] if s['name']=='memory.recall']
    assert len(recalls)==1 and len(recalls[0]['outputs']['candidates'])==5
    assert all(c['content'] and c['content_origin']=='execution_snapshot' for c in recalls[0]['outputs']['candidates'])
    assert len(recalls[0]['outputs']['selected'])==3
    requests=[s for s in run['steps'] if s['name']=='model.request']
    assert [(s['inputs']['iteration'],s['inputs']['attempt']) for s in requests]==[(1,1),(1,2),(2,1),(3,1)]
    assert [s['request_outcome'] for s in requests]==['failed','confirmed','confirmed','confirmed']
    final_tools=[i for i in requests[-1]['outputs']['injections'] if (i['source_ref'] or '').startswith('tool:')]
    assert len(final_tools)==2 and len({i['source_ref'] for i in final_tools})==2
    assert detail['summary']['request_chars']==sum(s['outputs']['request_chars'] for s in requests[1:])
    assert 0<detail['summary']['char_ratio']<=1
    assert detail['summary']['main_usage']['call_count']==4
    assert detail['summary']['main_usage']['incomplete']  # failed request did not expose usage
    document=next(s for s in run['steps'] if s['name']=='markdown.read')
    reference=document['outputs']['source_ref']
    manual.write_text('更新后的内容',encoding='utf-8')
    assert source_detail(storage.db.path,rows[0]['trace_id'],reference)['content']=='更新后的内容'
    assert run_detail(storage.db.path,run['run_id'],rows[0]['trace_id'])['steps']==run['steps']
    assert document['outputs']['content']=='请先说结论。'
    manual.unlink()
    assert run_detail(storage.db.path,run['run_id'],rows[0]['trace_id'])['steps']==run['steps']
    with storage.db.read() as conn:
        columns = {row[1] for row in conn.execute('PRAGMA table_info(turns)')}
        assert 'turn_json' not in columns and 'memory_run' not in columns
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='memory_trace_events'").fetchone()
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()


def test_terminal_evidence_is_idempotent_conflicts_rollback_and_scopes_are_verified(tmp_path):
    storage=RuntimeStorage.open(tmp_path/'agent.db')
    scope=IdentityScope(user_id='alice'); first,_=turn(storage,scope)
    run=MemoryRun(scope_key=scope.storage_key,name='memory.turn',status='succeeded',finished_at=2,
        steps=(MemoryStep(name='read',status='succeeded',outputs={'content':'original'}),))
    storage.memory_traces.put(run,turn_ids=(first.turn_id,))
    storage.memory_traces.put(run,turn_ids=(first.turn_id,))
    assert len(storage.memory_traces.list())==1
    with pytest.raises(AuditConflictError):
        storage.memory_traces.put(run.model_copy(update={'outputs':{'changed':True}}))
    other,_=turn(storage,IdentityScope(user_id='bob'))
    with pytest.raises(IntegrityError): storage.memory_traces.put(run,turn_ids=(other.turn_id,))
    assert read_traces(storage.db.path)[1]==1
    unrelated=MemoryRun(scope_key=scope.storage_key,name='maintenance')
    storage.memory_traces.put(unrelated)
    trace_id=read_traces(storage.db.path)[0][0]['trace_id']
    with pytest.raises(CatalogError): run_detail(storage.db.path,unrelated.run_id,trace_id)
    with pytest.raises(CatalogError): source_detail(storage.db.path,trace_id,'file:C:/unregistered')


def test_foreground_trace_excludes_linked_background_runs_without_changing_jobs(tmp_path):
    storage=RuntimeStorage.open(tmp_path/'agent.db')
    scope=IdentityScope(user_id='alice'); record,_=turn(storage,scope)
    foreground=MemoryRun(scope_key=scope.storage_key,name='memory.turn',status='succeeded',finished_at=2,
        steps=(MemoryStep(name='markdown.read',status='loaded',outputs={'content':'foreground snapshot'}),))
    background=MemoryRun(scope_key=scope.storage_key,name='memory.extract',job_ids=('async-job',),
        steps=(MemoryStep(name='provider.request',outputs={'call_id':'physical','usage':{'input_tokens':500}}),))
    storage.memory_traces.put(foreground,turn_ids=(record.turn_id,))
    storage.memory_traces.put(background,turn_ids=(record.turn_id,))
    rows,total=read_traces(storage.db.path)
    assert total==1 and rows[0]['document_count']==1 and rows[0]['tool_call_count']==0
    detail=trace_detail(storage.db.path,rows[0]['trace_id'])
    assert [run['run_id'] for run in detail['runs']]==[foreground.run_id]
    assert [step['name'] for step in detail['steps']]==['markdown.read']
    assert 'async-job' not in json.dumps(detail)
    assert list_runs(storage.db.path,job_id='async-job')['total']==1
    assert run_detail(storage.db.path,background.run_id)['steps'][0]['outputs']['usage']['input_tokens']==500
    with pytest.raises(CatalogError): read_traces(storage.db.path,filters={'job_id':'async-job'})


def test_trace_common_fields_status_filter_and_pagination_use_one_contract(tmp_path):
    storage=RuntimeStorage.open(tmp_path/'agent.db')
    scope=IdentityScope(user_id='alice')
    for index,(completed,step_status,diagnostics,expected) in enumerate([
            (True,'loaded',[],'ok'),(True,'failed',[],'degraded'),
            (True,'loaded',[{'code':'fallback'}],'degraded'),(False,'failed',[],'failed')]):
        record,_=turn(storage,scope,finished=100+index,completed=completed)
        run=MemoryRun(scope_key=scope.storage_key,name='memory.turn',status='succeeded',steps=(
            MemoryStep(name='markdown.read',status=step_status,outputs={'diagnostics':diagnostics}),))
        storage.memory_traces.put(run,turn_ids=(record.turn_id,))
        rows,total=read_traces(storage.db.path,filters={'turn_id':record.turn_id})
        assert total==1 and rows[0]['status']==expected
        assert rows[0]['created_at']==str(100+index)
        assert 'started_at' not in rows[0] and 'finished_at' not in rows[0]
        detail=trace_detail(storage.db.path,rows[0]['trace_id'])
        assert detail['trace']['status']==expected and detail['trace']['created_at']==rows[0]['created_at']
    assert TRACE_COLUMNS[:6]==COMMON_TRACE_COLUMNS
    assert status_options(storage.db.path)==['degraded','failed','ok']
    first,total=read_traces(storage.db.path,filters={'status':'degraded'},limit=1)
    second,total2=read_traces(storage.db.path,filters={'status':'degraded'},limit=1,offset=1)
    assert total==total2==2 and first[0]['turn_id']!=second[0]['turn_id']
    assert first[0]['created_at']>second[0]['created_at']


def test_old_candidate_content_requires_exact_revision_and_never_rewrites_evidence(tmp_path):
    storage=RuntimeStorage.open(tmp_path/'agent.db')
    scope=IdentityScope(user_id='alice'); record,_=turn(storage,scope)
    same=card(storage,scope,identity='same'); changed=card(storage,scope,identity='changed')
    run=MemoryRun(scope_key=scope.storage_key,name='memory.turn',steps=(MemoryStep(name='memory.recall',outputs={
        'candidates':[{'source_ref':'card:same','source_version':'1'},
            {'source_ref':'card:changed','source_version':'2'},
            {'source_ref':'card:missing','source_version':'1'},
            {'source_ref':'card:frozen','source_version':'1','content':'frozen text','content_origin':'execution_snapshot'}]}),))
    storage.memory_traces.put(run,turn_ids=(record.turn_id,))
    trace_id=read_traces(storage.db.path)[0][0]['trace_id']
    candidates=trace_detail(storage.db.path,trace_id)['steps'][0]['outputs']['candidates']
    assert same.payload['action'] in candidates[0]['content'] and candidates[0]['content_origin']=='current_same_revision'
    assert candidates[1]['content'] is None and candidates[2]['content'] is None
    assert candidates[3]['content']=='frozen text'
    assert 'content' not in run_detail(storage.db.path,run.run_id)['steps'][0]['outputs']['candidates'][0]
    storage.memory.put(same.model_copy(update={'payload':{**same.payload,'action':'new action'}}),expected_revision=1)
    assert trace_detail(storage.db.path,trace_id)['steps'][0]['outputs']['candidates'][0]['content'] is None


def test_shared_extraction_has_one_physical_call_and_decisions_keep_real_turns(tmp_path):
    storage=RuntimeStorage.open(tmp_path/'agent.db',memory_schedule_config=MemoryScheduleConfig(automatic=False))
    scope=IdentityScope(user_id='alice')
    first,_=turn(storage,scope,'Atlas使用Python3.11'); second,_=turn(storage,scope,'今天临时练习')
    class Model:
        name='test'; model_name='extractor'
        def chat(self,messages,**kwargs):
            return ModelResponse(text=json.dumps({'cards':[dict(kind='ongoing_fact',subject='Atlas',attribute='state',
                content='Atlas使用Python3.11',keywords=['Atlas'],source_turn_refs=['T1'])],
                'skipped':[dict(source_turn_refs=['T2'],reason='temporary')]}),usage={'input_tokens':42,'output_tokens':8})
    with storage.db.write() as conn:
        enqueue_memory_job(conn,scope_key=scope.storage_key,job_type='extract',identity='batch',input={'turn_ids':[first.turn_id,second.turn_id]})
    worker=MemoryReviewWorker(storage,MemoryBatchReviewer(MemoryExtractor(Model(),storage.memory)),storage.review_committer)
    assert worker.process_pending()==1
    runs=storage.memory_traces.list(job_id='batch')
    assert len(runs)==1 and runs[0].status=='succeeded'
    assert sum('call_id' in s.outputs for s in runs[0].steps)==1
    decisions=next(s for s in runs[0].steps if s.name=='memory.commit').outputs['decisions']
    assert {(tuple(d['turn_ids']),d['status']) for d in decisions}=={((first.turn_id,),'created'),((second.turn_id,),'skipped')}
    assert read_traces(storage.db.path)[1]==0  # asynchronous-only entries are not turn traces
    batch=list_runs(storage.db.path,job_id='batch')
    assert batch['total']==1 and batch['runs'][0]['shared']
    execution=run_detail(storage.db.path,batch['runs'][0]['run_id'])
    assert next(s for s in execution['steps'] if s['outputs'].get('call_id'))['outputs']['usage']['input_tokens']==42
    all_calls=[s.outputs['call_id'] for r in storage.memory_traces.list() for s in r.steps if 'call_id' in s.outputs]
    assert len(all_calls)==len(set(all_calls))==1


def test_shared_jev_usage_once_with_frozen_evidence_and_idempotent_results(tmp_path):
    storage=RuntimeStorage.open(tmp_path/'agent.db')
    scope=IdentityScope(user_id='alice'); item=card(storage,scope)
    first,_=turn(storage,scope,tool=True,exposure=item); turn(storage,scope,tool=True,exposure=item)
    requests=[]
    def respond(request):
        requests.append(request)
        return httpx.Response(200,json={'answers':{'a1':{'choice':'yes'},'e1':{'choice':'helpful'},
            'a2':{'choice':'yes'},'e2':{'choice':'helpful'}},'usage':{'input_tokens':120,'output_tokens':6}})
    judge=SystemOneExperienceJudge(api_key='test',base_url='https://judge.test',model='judge',client=httpx.Client(transport=httpx.MockTransport(respond)))
    assert MemoryReflection(storage,judge,MemoryExperienceConfig(),clock=lambda:time.time()+181).run_once()
    assert len(requests)==1
    runs=storage.memory_traces.list()
    assert sum('call_id' in s.outputs for r in runs for s in r.steps)==1
    jobs=storage.memory_jobs.list(job_type='reflection')
    assert all(j.status=='completed' and j.result['adopted']=='yes' for j in jobs)
    before=storage.memory.get(item.card_id).model_dump()
    saved=storage.memory_traces.get(attempt_run_id(jobs[0]))
    storage.memory_jobs.complete_reflection(jobs[0],jobs[0].result)
    assert storage.memory.get(item.card_id).model_dump()==before
    assert storage.memory_traces.get(saved.run_id)==saved
    assert read_traces(storage.db.path,filters={'turn_id':first.turn_id})[1]==0
    physical=[s for r in runs for s in r.steps if 'call_id' in s.outputs]
    assert physical[0].outputs['usage']['input_tokens']==120
    assert any(s.name=='reflection.evidence' and s.inputs['evidence'] for r in runs for s in r.steps)


def test_expired_attempt_cannot_replace_retry_or_apply_old_version(tmp_path):
    storage=RuntimeStorage.open(tmp_path/'agent.db')
    scope=IdentityScope(user_id='alice'); item=card(storage,scope); turn(storage,scope,tool=True,exposure=item)
    first=storage.memory_jobs.claim(job_type='reflection',lease_ms=10)
    second=storage.memory_jobs.claim(job_type='reflection',now=first.lease_expires_at+1)
    stale=storage.memory_traces.get(attempt_run_id(first))
    assert stale.status=='abandoned' and stale.finished_at is None
    with pytest.raises(LeaseLostError): storage.memory_jobs.complete_reflection(first,dict(adopted='unknown',effect='unknown',evidence_refs=[],reason='late'))
    storage.memory.put(item.model_copy(update={'payload':{**item.payload,'action':'使用另一个解释器'}}),expected_revision=1)
    storage.memory_jobs.complete_reflection(second,dict(adopted='unknown',effect='unknown',evidence_refs=[],reason='none'),now=second.lease_expires_at-1)
    applied=next(s for s in storage.memory_traces.get(attempt_run_id(second)).steps if s.name=='reflection.apply')
    assert applied.status=='ignored' and applied.outputs['reason']=='revision_mismatch'
    assert storage.memory.get(item.card_id).judge_count==0


@pytest.mark.parametrize('ark',[False,True])
def test_embedding_physical_calls_and_orphan_maintenance_remain_inspectable(tmp_path,ark):
    storage=RuntimeStorage.open(tmp_path/'agent.db'); scope=IdentityScope(user_id='alice')
    for i in range(2): card(storage,scope,identity=f'c{i}')
    seen=[]
    def respond(request):
        seen.append(request)
        data={'embedding':[1.,0.]} if ark else [dict(index=i,embedding=[1.,0.]) for i in range(2)]
        return httpx.Response(200,json={'data':data,'usage':{'input_tokens':10,'output_tokens':0}})
    embedding=(ArkEmbedding if ark else OpenAIEmbedding)('https://embed.test','key','embed',client=httpx.Client(transport=httpx.MockTransport(respond)))
    result=MemoryEmbeddingWorker(storage,embedding).run_once()
    assert result.embedded==2 and len(seen)==(2 if ark else 1)
    runs=storage.memory_traces.list()
    calls=[s for r in runs for s in r.steps if 'call_id' in s.outputs]
    assert len(calls)==len(seen)
    assert read_traces(storage.db.path)[1]==0
    assert list_runs(storage.db.path,card_id='c0')['total']==2
    assert all(not r['turn_ids'] for r in list_runs(storage.db.path)['runs'])
    assert all('vector' not in r.model_dump_json() for r in runs)


def test_rebuild_backs_up_old_trace_only_and_keeps_business_facts(tmp_path,monkeypatch):
    original=migrations._SCHEMA_DIR; schema=tmp_path/'pre-trace'; schema.mkdir()
    for path in original.glob('*.sql'):
        if path.stem != '021_memory_execution_traces': shutil.copyfile(path,schema/path.name)
    with monkeypatch.context() as patch:
        patch.setattr(migrations,'_SCHEMA_DIR',schema)
        old=RuntimeStorage.open(tmp_path/'agent.db')
    scope=IdentityScope(user_id='alice'); record,_=turn(old,scope); item=card(old,scope)
    with old.db.write() as conn:
        conn.execute("INSERT INTO memory_trace_events(event_id,event_type,status,created_at) VALUES ('old','load','loaded',1)")
        before={table:conn.execute('SELECT * FROM '+table).fetchall() for table in ('turns','messages','memory_cards','memory_jobs')}
    storage=RuntimeStorage.open(old.db.path)
    backups=list((tmp_path/'backups').glob('*before-memory-executions*.db'))
    assert len(backups)==1
    with sqlite3.connect(backups[0]) as conn: assert conn.execute('SELECT event_id FROM memory_trace_events').fetchone()[0]=='old'
    with storage.db.read() as conn:
        for table,rows in before.items(): assert conn.execute('SELECT * FROM '+table).fetchall()==rows
        assert conn.execute('SELECT count(*) FROM memory_traces').fetchone()[0]==0
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='memory_trace_events'").fetchone()
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
    RuntimeStorage.open(storage.db.path)
    assert len(list((tmp_path/'backups').glob('*before-memory-executions*.db')))==1


def test_late_provider_usage_is_retained_without_applying_stale_results(tmp_path):
    from agent.core.memory.memory_trace import MemoryRecorder, trace_operation, record_model_call
    storage=RuntimeStorage.open(tmp_path/'agent.db'); scope=IdentityScope(user_id='alice')
    record,_=turn(storage,scope)
    with storage.db.write() as conn:
        enqueue_memory_job(conn,scope_key=scope.storage_key,job_type='extract',identity='late',input={'turn_ids':[record.turn_id]})
    first=storage.memory_jobs.claim(job_type='extract',lease_ms=10)
    moment=first.lease_expires_at-1
    recorder=MemoryRecorder(storage.memory_traces.get(attempt_run_id(first)),
        on_change=lambda run: storage.memory_traces.record_job(first,run,now=moment))
    with recorder.activate(),trace_operation('extract'):
        second=storage.memory_jobs.claim(job_type='extract',now=first.lease_expires_at+1)
        moment=first.lease_expires_at+2
        record_model_call(ModelCallSnapshot(attempt=1,started_at=time.time(),finished_at=time.time(),duration_ms=0,
            usage={'input_tokens':17,'output_tokens':2}))
    assert storage.memory_jobs.get('late').claim_token==second.claim_token
    assert storage.memory_traces.get(attempt_run_id(first)).status=='abandoned'
    assert storage.memory_traces.get(attempt_run_id(second)).status=='running'
    calls=[step for run in storage.memory_traces.list() for step in run.steps if step.outputs.get('call_id')]
    assert len(calls)==1 and calls[0].outputs['usage']['input_tokens']==17


def test_card_job_and_trace_completion_rollback_together(tmp_path):
    storage=RuntimeStorage.open(tmp_path/'agent.db',memory_schedule_config=MemoryScheduleConfig(automatic=False))
    scope=IdentityScope(user_id='alice'); record,session=turn(storage,scope,'Atlas使用Python3.11')
    class Model:
        def chat(self,messages,**kwargs):
            return ModelResponse(text=json.dumps({'cards':[dict(kind='ongoing_fact',subject='Atlas',attribute='state',
                content='Atlas使用Python3.11',keywords=['Atlas'],source_turn_refs=['T1'])],'skipped':[]}))
    result=MemoryBatchReviewer(MemoryExtractor(Model(),storage.memory)).review_batch((record,),(session,))
    with storage.db.write() as conn:
        enqueue_memory_job(conn,scope_key=scope.storage_key,job_type='extract',identity='atomic',input={'turn_ids':[record.turn_id]})
    job=storage.memory_jobs.claim(job_type='extract')
    original=storage.memory_traces.get(attempt_run_id(job))
    with storage.db.write() as conn:
        conn.execute("CREATE TRIGGER fail_trace_completion BEFORE UPDATE ON memory_runs "
            "WHEN new.status='succeeded' BEGIN SELECT RAISE(ABORT,'test completion failure'); END")
    with pytest.raises(sqlite3.IntegrityError,match='test completion failure'):
        storage.review_committer.commit(job,result)
    assert storage.memory.search(scope)==()
    assert storage.memory_jobs.get(job.job_id).status=='running'
    assert storage.memory_traces.get(original.run_id)==original


def test_tool_return_without_next_request_is_recorded_without_exposure(tmp_path):
    storage=RuntimeStorage.open(tmp_path/'agent.db')
    source=SessionSource(channel='cli',chat_id='last',chat_type='dm',user_id='alice'); scope=build_memory_scope(source)
    item=card(storage,scope)
    tools=ToolSet(); tools.register(MemoryReadTool(MemoryRetriever(storage.db)))
    class Model:
        def chat(self,messages,**kwargs):
            return ModelResponse(tool_calls=[ToolCallRequest(id='last',name='memory_read',arguments={'reference':'card:'+item.card_id})])
    result=_run_turn(storage, Model(), source, '读取', session_key='last', tools=tools, max_iterations=1)
    assert result.persistence_error is None
    rows,total=read_traces(storage.db.path)
    assert total==1
    detail=trace_detail(storage.db.path,rows[0]['trace_id'])
    steps=run_detail(storage.db.path,detail['runs'][0]['run_id'],rows[0]['trace_id'])['steps']
    assert any(s['name']=='memory_read' and s['outputs']['content'] for s in steps)
    assert detail['summary']['memory_chars']==0 and detail['summary']['injected_source_count']==0


def test_freeze_failure_keeps_partial_evidence_without_a_model_request(tmp_path):
    from agent.core.memory.memory_trace import trace_operation
    storage=RuntimeStorage.open(tmp_path/'agent.db')
    source=SessionSource(channel='cli',chat_id='bad',chat_type='dm',user_id='alice')
    class Context:
        def freeze(self,*args,**kwargs):
            with trace_operation('markdown.read') as evidence:
                evidence['outputs']={'content':'already read'}
            raise RuntimeError('freeze failed')
    class Model:
        def chat(self,*args,**kwargs): raise AssertionError('must not call a model')
    result=_run_turn(storage, Model(), source, 'hello', session_key='bad', memory=_FreezeMemory(Context()))
    assert result.persistence_error is None
    rows,total=read_traces(storage.db.path)
    assert total==1 and rows[0]['status']=='failed'
    detail=trace_detail(storage.db.path,rows[0]['trace_id'])
    run=run_detail(storage.db.path,detail['runs'][0]['run_id'],rows[0]['trace_id'])
    assert run['steps'][0]['outputs']['content']=='already read'
    assert not any(s['name']=='model.request' for s in run['steps'])


def test_embedding_failure_retains_reported_usage_and_exact_inputs(tmp_path):
    storage=RuntimeStorage.open(tmp_path/'agent.db'); scope=IdentityScope(user_id='alice'); item=card(storage,scope)
    embedding=OpenAIEmbedding('https://embed.test','key','embed',client=httpx.Client(transport=httpx.MockTransport(
        lambda request:httpx.Response(500,json={'usage':{'input_tokens':7,'output_tokens':0}}))))
    assert MemoryEmbeddingWorker(storage,embedding).run_once().errors==1
    runs=storage.memory_traces.list(card_id=item.card_id)
    calls=[s for r in runs for s in r.steps if s.outputs.get('call_id')]
    assert len(calls)==1 and calls[0].status=='failed' and calls[0].outputs['usage']['input_tokens']==7
    cache=next(r for r in runs if r.name=='embedding.cache')
    assert cache.status=='failed' and cache.inputs['cards'][0]['source_version']=='1'
    assert json.loads(cache.inputs['cards'][0]['content'])==item.payload
