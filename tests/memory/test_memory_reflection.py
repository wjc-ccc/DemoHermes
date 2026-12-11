"""空闲反思仅使用实际曝光正文和之后的动作，不补造收益。"""
from dataclasses import replace
import time
import pytest
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.core.memory.memory_reflection import MemoryReflection,_validated_judgment,_excerpts
from agent.types.memory.experience import MemoryExperienceConfig
from agent.types.memory.feedback import MemoryUsageResultItem
from agent.types.memory.scope import IdentityScope
from tests.memory.minimal_fixtures import card,turn


class Judge:
    def __init__(self,fail=False): self.requests=[];self.fail=fail
    def judge_usage(self,requests):
        self.requests.extend(requests)
        if self.fail: raise RuntimeError("offline")
        return [MemoryUsageResultItem(r.job_id,"yes","helpful","工具验收支持",tuple(e["reference"] for e in r.evidence)) for r in requests]


def scenario(tmp_path,*,tools=True):
    storage=RuntimeStorage.open(tmp_path/"agent.db");scope=IdentityScope(user_id="alice")
    item=card(storage,scope);record,session=turn(storage,scope,tool=tools,exposure=item)
    judge=Judge();worker=MemoryReflection(storage,judge,MemoryExperienceConfig(),clock=lambda:time.time()+181)
    return storage,item,record,session,judge,worker


def test_only_promises_or_answers_cannot_become_helpful(tmp_path):
    storage,item,_,_,judge,worker=scenario(tmp_path,tools=False)
    assert worker.run_once()
    value=storage.memory_jobs.list(job_type="reflection")[0].result
    assert value["adopted"]=="yes" and value["effect"]=="unknown"
    assert storage.memory.get(item.card_id).helpful_count==0


def test_visible_page_not_hidden_card_is_sent_to_judge(tmp_path):
    storage,item,record,session,judge,worker=scenario(tmp_path)
    job=storage.memory_jobs.list(job_type="reflection")[0]
    page="只显示条件：核对解释器"
    with storage.db.write() as conn:
        conn.execute("UPDATE memory_jobs SET input_json=json_set(input_json,'$.visible_content',?) WHERE job_id=?",(page,job.job_id))
    worker.run_once()
    assert judge.requests[0].card["content"]==page
    assert "payload" not in judge.requests[0].card


def test_success_flag_without_substantive_result_stays_unknown(tmp_path):
    storage,item,_,_,_,worker=scenario(tmp_path)
    job=storage.memory_jobs.list(job_type="reflection")[0];request=worker._request(job)
    evidence=tuple({**e,"text":"success"} if e["kind"]=="outcome" else e for e in request.evidence)
    request=replace(request,evidence=evidence)
    value,_=_validated_judgment(dict(adopted="yes",effect="helpful",evidence_refs=[e["reference"] for e in evidence]),request)
    assert value["effect"]=="unknown"


def test_transport_failure_is_retry_with_no_negative_count(tmp_path):
    storage,item,_,_,judge,worker=scenario(tmp_path);judge.fail=True
    worker.run_once();job=storage.memory_jobs.list(job_type="reflection")[0]
    assert job.status=="pending" and job.attempt_count==1 and job.available_at>int(time.time()*1000)
    saved=storage.memory.get(item.card_id)
    assert saved.used_count==1 and saved.judge_count==saved.harmful_count==0


def test_future_messages_and_before_boundary_are_excluded(tmp_path):
    storage,item,_,session,judge,worker=scenario(tmp_path)
    job=storage.memory_jobs.list(job_type="reflection")[0]
    later=replace(job,input={**job.input,"after_seq":session.messages[-1].seq_id,"first_iteration":3})
    request=worker._request(later)
    assert not request.evidence and request.before_evidence
    assert all(e["kind"]=="action" for e in request.before_evidence)


def test_excerpt_offsets_always_point_into_original():
    text="a"*200+"pytest"+"b"*1400+"尾部"
    for span in _excerpts(text,("pytest",)):
        assert text[span["offset"]:span["offset"]+len(span["text"])]==span["text"]
