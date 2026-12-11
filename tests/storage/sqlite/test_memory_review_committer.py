"""固定来源、卡片、共享Trace与提取完成结果的事务契约。"""
import json
import pytest
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.core.storage.sqlite.memory_jobs import enqueue_memory_job
from agent.core.memory.memory_extractor import MemoryExtractor
from agent.core.memory.memory_batch_reviewer import MemoryBatchReviewer
from agent.types.memory.review_scheduler import MemoryScheduleConfig
from agent.types.memory.scope import IdentityScope
from agent.types.model import ModelResponse
from tests.memory.minimal_fixtures import turn


class Model:
    def __init__(self,content,update=False): self.content,self.update=content,update
    def chat(self,messages,**options):
        draft=dict(kind="ongoing_fact",subject="Atlas",attribute="state",content=self.content,keywords=["Atlas"],source_turn_refs=["T1"])
        if self.update: draft["update_card_ref"]="C1"
        return ModelResponse(text=json.dumps({"cards":[draft],"skipped":[]}))


def prepare(storage,scope,record,session,identity,*,update=False):
    model=Model(session.messages[0].content_text,update)
    result=MemoryBatchReviewer(MemoryExtractor(model,storage.memory)).review_batch((record,),(session,))
    with storage.db.write() as conn:
        enqueue_memory_job(conn,scope_key=scope.storage_key,job_type="extract",identity=identity,input={"turn_ids":[record.turn_id]})
    job=storage.memory_jobs.claim(job_type="extract")
    assert job.job_id==identity
    return job,result


def env(tmp_path):
    storage=RuntimeStorage.open(tmp_path/"agent.db",memory_schedule_config=MemoryScheduleConfig(automatic=False))
    return storage,IdentityScope(user_id="alice")


def test_card_trace_and_job_are_committed_once(tmp_path):
    storage,scope=env(tmp_path);record,session=turn(storage,scope,"Atlas使用Python3.11")
    job,result=prepare(storage,scope,record,session,"first")
    storage.review_committer.commit(job,result)
    assert len(storage.memory.search(scope)) == 1
    before = storage.memory_jobs.get(job.job_id)
    storage.review_committer.commit(job,result)
    assert storage.memory_jobs.get(job.job_id) == before
    assert len(storage.memory.search(scope))==1
    stored=storage.memory_jobs.get(job.job_id)
    assert stored.status=="completed" and any(step.outputs.get('decisions')
        for run in storage.memory_traces.list(job_id=job.job_id) for step in run.steps)
    assert storage.memory.search(scope)[0].source_refs[0].source_id==record.user_message_id


def test_repeated_fact_adds_sources_without_new_revision(tmp_path):
    storage,scope=env(tmp_path)
    for number in range(2):
        record,session=turn(storage,scope,"Atlas使用Python3.11")
        job,result=prepare(storage,scope,record,session,str(number))
        storage.review_committer.commit(job,result)
    cards=storage.memory.search(scope)
    assert len(cards)==1 and cards[0].revision==1 and len(cards[0].source_refs)==2


def test_deleted_card_is_not_restored_by_old_source(tmp_path):
    storage,scope=env(tmp_path);record,session=turn(storage,scope,"Atlas使用Python3.11",finished=10)
    job,result=prepare(storage,scope,record,session,"first")
    storage.review_committer.commit(job,result)
    card=storage.memory.search(scope)[0]
    storage.memory.soft_delete(card.card_id,expected_revision=1)
    job,result=prepare(storage,scope,record,session,"replay")
    storage.review_committer.commit(job,result)
    assert not storage.memory.search(scope)
    assert storage.memory_jobs.get(job.job_id).result["rejected"][0]["reason"]=="deleted_source_not_newer"


def test_older_source_cannot_reverse_newer_fact_even_when_target_was_visible(tmp_path):
    storage,scope=env(tmp_path)
    older,oldsession=turn(storage,scope,"明确更正Atlas使用Python3.10",finished=10)
    latest,newsession=turn(storage,scope,"明确更正Atlas使用Python3.11",finished=20)
    job,result=prepare(storage,scope,latest,newsession,"latest")
    storage.review_committer.commit(job,result)
    job,result=prepare(storage,scope,older,oldsession,"older",update=True)
    storage.review_committer.commit(job,result)
    assert "3.11" in storage.memory.search(scope)[0].payload["content"]
    assert storage.memory_jobs.get(job.job_id).result["rejected"][0]["reason"]=="older_source_cannot_correct"
