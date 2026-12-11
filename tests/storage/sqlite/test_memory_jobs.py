"""reflection任务同时承担曝光明细，提交凭证和计数保持原子。"""
import time
import pytest
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.core.storage.sqlite.memory_jobs import enqueue_memory_job
from agent.core.storage.sqlite.errors import IntegrityError,LeaseLostError
from agent.types.memory.scope import IdentityScope
from tests.memory.minimal_fixtures import card,turn,reflection


@pytest.fixture
def env(tmp_path):
    return RuntimeStorage.open(tmp_path/"agent.db"),IdentityScope(user_id="alice")


def test_source_binding_scope_and_exposure_boundary(env):
    storage,scope=env;item=card(storage,scope);record,session=turn(storage,scope,tool=True)
    with storage.db.write() as conn:
        with pytest.raises(IntegrityError):
            storage.memory_jobs.record_exposure(conn,scope=scope,card_id=item.card_id,card_revision=1,
                turn_id="fabricated",model_key="model",visible_content="abc",first_iteration=1,after_seq=0)
        assert storage.memory_jobs.record_exposure(conn,scope=IdentityScope(user_id="bob"),card_id=item.card_id,
            card_revision=1,turn_id=record.turn_id,model_key="model",visible_content="abc",first_iteration=1,after_seq=0) is None


def test_feedback_cannot_cite_foreign_turn_or_pre_exposure_action(env):
    storage,scope=env;item=card(storage,scope);job,result=reflection(storage,scope,item)
    _, other_session=turn(storage,scope,tool=True)
    with pytest.raises(IntegrityError):
        storage.memory_jobs.rejudge(job.job_id,{**result,"evidence_refs":["tool:"+other_session.tool_calls[0].tool_call_id]})
    assert storage.memory.get(item.card_id).helpful_count==1
    with storage.db.write() as conn:
        conn.execute("UPDATE memory_jobs SET input_json=json_set(input_json,'$.after_seq',999) WHERE job_id=?",(job.job_id,))
    with pytest.raises(IntegrityError): storage.memory_jobs.rejudge(job.job_id,result)


def test_extract_retry_blocks_newer_same_scope_but_not_other_user(env):
    storage,scope=env
    with storage.db.write() as conn:
        for identity,key in (("first",scope.storage_key),("second",scope.storage_key),("other","bob")):
            enqueue_memory_job(conn,scope_key=key,job_type="extract",identity=identity,input={"turn_ids":[]},now=0)
    first=storage.memory_jobs.claim(job_type="extract",now=0)
    assert first.job_id=="first"
    storage.memory_jobs.fail(first,"retry",available_at=60000,now=1)
    other=storage.memory_jobs.claim(job_type="extract",now=2)
    assert other.job_id=="other"
    storage.memory_jobs.complete(other,{},now=2)
    assert storage.memory_jobs.claim(job_type="extract",now=3) is None
    retry=storage.memory_jobs.claim(job_type="extract",now=60000)
    assert retry.job_id=="first"
    storage.memory_jobs.complete(retry,{},now=60001)
    assert storage.memory_jobs.claim(job_type="extract",now=60002).job_id=="second"


def test_completed_task_rejects_expired_worker_and_keeps_first_result(env):
    storage,scope=env
    with storage.db.write() as conn:
        enqueue_memory_job(conn,scope_key=scope.storage_key,job_type="extract",identity="job",input={},now=0)
    old=storage.memory_jobs.claim(job_type="extract",now=0,lease_ms=10)
    current=storage.memory_jobs.claim(job_type="extract",now=10,lease_ms=100)
    storage.memory_jobs.complete(current,{"card_ids":[]},now=11)
    with pytest.raises(LeaseLostError): storage.memory_jobs.complete(old,{"card_ids":["wrong"]},now=12)
    assert storage.memory_jobs.get("job").result=={"card_ids":[]}
