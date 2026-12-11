"""失败提取的实际调用留在共享Trace，不塞进任务结果副本。"""
from agent.core.memory.memory_extractor import MemoryExtractor
from agent.core.memory.memory_batch_reviewer import MemoryBatchReviewer
from agent.core.memory.memory_review_worker import MemoryReviewWorker
from agent.types.memory.review_scheduler import MemoryScheduleConfig
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.types.memory.scope import IdentityScope
from agent.types.model import ModelResponse
from tests.memory.minimal_fixtures import turn


def test_failed_model_usage_is_preserved_in_shared_trace(tmp_path):
    storage=RuntimeStorage.open(tmp_path/"agent.db",memory_schedule_config=MemoryScheduleConfig(batch_turns=1))
    turn(storage,IdentityScope(user_id="alice"))
    class Model:
        def chat(self,messages,**options): return ModelResponse(text="invalid-json",usage={"prompt_tokens":37,"completion_tokens":2})
    worker=MemoryReviewWorker(storage,MemoryBatchReviewer(MemoryExtractor(Model(),storage.memory)),storage.review_committer)
    assert worker.process_pending()==1
    job=storage.memory_jobs.list()[0]
    assert job.status=="pending" and job.result is None
    trace=storage.memory_traces.list(job_id=job.job_id)[0]
    call=next(step for step in trace.steps if step.outputs.get("call_id"))
    assert trace.job_ids==(job.job_id,) and call.outputs['usage']["prompt_tokens"]==37
    assert any(step.status=='failed' for step in trace.steps)
