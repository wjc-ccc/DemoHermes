"""正式 Agent 的隔离日常执行器；工具只修改模拟世界。"""
from __future__ import annotations

from dataclasses import asdict
import time

from scripts.evaluation_agent import EvaluationAgent
from agent.core.agent_loop_trace import AgentLoopTrace
from agent.types.agent_loop import LoopConfig
from agent.core.event_bus import EventBus
from agent.types.memory.review_worker import MemoryReviewConfig
from agent.types.memory.experience import experience_model_key
from agent.core.memory.memory_batch_reviewer import MemoryBatchReviewer
from agent.core.memory.memory_extractor import MemoryExtractor
from agent.core.memory.memory_review_worker import MemoryReviewWorker
from agent.core.perception.perception_anchor import ModelAnchorBuilder
from agent.core.perception.perception_engine import PerceptionBuilder
from agent.core.perception.perception_trace import PerceptionTrace
from agent.core.tools.module import Tools
from scripts.evaluation_agent import EvaluationTools, FrozenEvaluationMemory, run_evaluation_turn
from agent.types.conversation import Message
from agent.types.memory.snapshot import ExperienceEntry, MemorySnapshot
from agent.types.memory.source import TurnRecord
from agent.types.perception.admission import AdmissionPolicy
from agent.types.perception.anchor import AnchorConfig
from agent.types.perception.engine import PerceptionConfig
from scripts.daily_memory_store import AuditedModel
from scripts.daily_memory_tools import make_world, restore_world, tools_for_world, judge_task


from agent.types.eval.daily_memory_runtime import DailyMemoryRuntimeConfig
_CONFIG = DailyMemoryRuntimeConfig()

DAILY_SYSTEM = (
    _CONFIG.daily_system
)


class DailyPerception(PerceptionBuilder):
    def _load_nonhistory(self, **kwargs):
        return [(name,{"role":"system","content":DAILY_SYSTEM}) if name=="system_prompt" else (name,item)
                for name,item in super()._load_nonhistory(**kwargs)]


class ExperienceOnlySnapshot(MemorySnapshot):
    def render_manual(self) -> str:
        return ""


def experience_snapshot(hits, scope, session_id):
    entries=[ExperienceEntry(reference=hit.reference,match_reason=hit.match_reason,content=hit.content or hit.snippet,
                             card_id=hit.card_id,revision=hit.revision) for hit in hits]
    return ExperienceOnlySnapshot(scope=scope,session_id=session_id,built_at=time.time(),
        experience_entries=tuple(entries))


def run_execution_turn(storage,scope,case,world,text,delegate,store,task,session_key=None,hits=(),context_judge=None,probe=False,extra_tools=()):
    session=storage.sessions.get_or_create(session_key or task["task_id"],scope=scope,channel="daily-memory-eval")
    snapshot=experience_snapshot(hits,scope,session.session_id)
    trace=PerceptionTrace()
    loop_trace=AgentLoopTrace(EventBus(),trace)
    tools=Tools(trace=loop_trace)
    tools.load(EvaluationTools(*tools_for_world(world),*extra_tools))
    tools.prepare()
    phase="source" if task["suite"]=="source" else "display_execution" if task["suite"]=="display_probe" else "lifecycle"
    model=AuditedModel(delegate,store,task,phase,
        context_tokens=_CONFIG.run_execution_turn_context_tokens,max_tool_rounds=_CONFIG.run_execution_turn_max_tool_rounds)
    config=PerceptionConfig(output_token_limit=_CONFIG.run_execution_turn_output_token_limit, anchor_config=AnchorConfig(enabled=_CONFIG.run_execution_turn_enabled, compression_trigger_tokens=_CONFIG.run_execution_turn_compression_trigger_tokens_when_enabled if probe else None, output_token_limit=_CONFIG.run_execution_turn_output_token_limit_when_enabled if probe else None, keep_recent_turns=_CONFIG.run_execution_turn_keep_recent_turns_when_enabled if probe else _CONFIG.run_execution_turn_keep_recent_turns_otherwise))
    anchor=ModelAnchorBuilder(AuditedModel(delegate,store,task,"anchor"), config=config.anchor_config)
    perception=DailyPerception(trace=trace,config=config,anchor_builder=anchor,
        context_judge=context_judge,admission_policy=AdmissionPolicy(mode=_CONFIG.run_execution_turn_mode_when_enabled if probe else _CONFIG.run_execution_turn_mode_otherwise))
    memory=FrozenEvaluationMemory(storage,snapshot)
    agent=EvaluationAgent(model,evaluation_scope=scope,perception=perception,tools=tools,skills=None,trace=loop_trace,
        store=storage.sessions,memory=memory,
        config=LoopConfig(max_iterations=_CONFIG.run_execution_turn_max_iterations,model_retries=_CONFIG.run_execution_turn_model_retries))
    event_start=len(world.events)
    try:
        result=run_evaluation_turn(agent,session,scope,text)
    finally:
        tools.stop()
    captured=trace.get(result.turn_id)
    session=storage.sessions.get_session(result.session_id)
    builds=captured.model_dump(mode="json").get("builds",[]) if captured else []
    return {"turn_id":result.turn_id,"completed":result.completed,"error":result.error,
        "execution_protocol":"daily-tools-v2-explicit-parameter-schema",
        "verification_rendering":"concise-text-with-full-structured-data",
        "answer":result.final_text,"runtime_path":str(storage.db.path),"world":world.snapshot(),
        "events":world.events[event_start:],"oracle":judge_task(world,case),
        "messages":[m.model_dump(mode="json") for m in session.messages],"context":builds,
        "anchor":session.context_anchor.model_dump(mode="json") if session.context_anchor else None,
        "context_jev":{key:value.model_dump(mode="json") for key,value in session.context_verdicts.items()},
        "cards":[storage.memory.get(hit.card_id).model_dump(mode="json") for hit in hits]}


def source_worker(storage,delegate,store,task):
    extraction=AuditedModel(delegate,store,task,"extraction",context_tokens=_CONFIG.source_worker_context_tokens)
    extractor=MemoryExtractor(extraction,storage.memory)
    return MemoryReviewWorker(storage,MemoryBatchReviewer(extractor),storage.review_committer)


def run_source_case(storage,scope,case,delegate,store):
    extraction_task=store.task(case["case_id"],"extraction")
    if extraction_task["status"]=="running":
        raise RuntimeError("建卡任务完成状态未确认，禁止自动再次付费")
    if extraction_task["status"]=="completed":
        return
    store.start(extraction_task)
    worker=source_worker(storage,delegate,store,extraction_task)
    world=make_world(case)
    worker.start()
    try:
        for step,text in enumerate(case["turns"],1):
            task=store.task(case["case_id"],"source",step=step)
            if task["status"]=="completed":
                import json
                world=restore_world(case,json.loads(task["result_json"])["world"])
                continue
            if not store.start(task):
                raise RuntimeError("来源任务已失败或完成状态不明，不自动重发")
            result=run_execution_turn(storage,scope,case,world,text,delegate,store,task,session_key=case["case_id"]+":source")
            store.finish(task,result,answer=result["answer"],status="completed" if result["completed"] else "failed")
            worker.notify()
            if not result["completed"]:
                raise RuntimeError("来源对话执行失败："+str(result["error"]))
            if step==5 and len(case["turns"])>5:
                wait_extraction(storage,worker)
        storage.review_scheduler.flush_all()
        worker.notify()
        wait_extraction(storage,worker)
        jobs=storage.memory_jobs.list(job_type="extract")
        cards=list(storage.memory.search(scope,"",limit=100))
        with storage.db.read() as conn:
            reviews=[__import__("json").loads(row[0]) for row in conn.execute(
                "SELECT result_json FROM memory_jobs WHERE job_type='extract' AND result_json IS NOT NULL")]
        result={"cards":[c.model_dump(mode="json") for c in cards],"jobs":[asdict(j) for j in jobs],
                "runtime_path":str(storage.db.path),"reviews":reviews,"world":world.snapshot(),"oracle":judge_task(world,case)}
        store.finish(extraction_task,result,status="completed" if all(j.status=="completed" for j in jobs) else "failed")
    except Exception as exc:
        store.finish(extraction_task,{"error":type(exc).__name__,"detail":str(exc),"runtime_path":str(storage.db.path)},status="failed")
        raise
    finally:
        worker.stop(timeout=_CONFIG.run_source_case_timeout)


def wait_extraction(storage,worker,timeout=_CONFIG.wait_extraction_timeout):
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        jobs=storage.memory_jobs.list(job_type="extract")
        if all(j.status in {"completed","failed"} for j in jobs):
            return
        worker.notify()
        time.sleep(_CONFIG.wait_extraction_poll_interval)
    raise TimeoutError("提取尚未完成；保留正在运行请求，不重新提交")
