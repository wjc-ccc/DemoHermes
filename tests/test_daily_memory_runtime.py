"""从正式执行入口检查日常测评的来源、幂等与付费请求账本。"""
import json

from agent.types.memory.review_scheduler import MemoryScheduleConfig
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.types.memory.scope import IdentityScope
from agent.types.model import ModelResponse
from scripts.daily_memory_cases import build_cases
from scripts.daily_memory_runtime import run_source_case
from scripts.daily_memory_store import DailyStore


class Model:
    name,model_name="offline","fixture"

    def chat(self,messages,tools=None,**options):
        text='{"cards":[],"skipped":[]}' if "长期记忆提炼器" in messages[0]["content"] else "已记录本项目要求。"
        return ModelResponse(text=text,usage={"input_tokens":20,"output_tokens":5})




def test_source_uses_formal_turn_queue_and_does_not_rebill_completed_case(tmp_path):
    store=DailyStore(tmp_path/"results.db")
    store.initialize()
    storage=RuntimeStorage.open(tmp_path/"runtime.db")
    case=build_cases()[0]
    scope=IdentityScope(tenant_id="daily-eval",user_id="shared")
    run_source_case(storage,scope,case,Model(),store)
    jobs=storage.memory_jobs.list(job_type="extract")
    assert len(jobs)==1 and jobs[0].status=="completed"
    assert len(jobs[0].input["turn_ids"])==5
    with store.db() as db:
        assert db.execute("SELECT COUNT(*) FROM daily_calls").fetchone()[0]==6
        assert db.execute("SELECT COUNT(*) FROM daily_tasks WHERE suite='source' AND status='completed'").fetchone()[0]==5
    run_source_case(storage,scope,case,Model(),store)
    with store.db() as db:
        assert db.execute("SELECT COUNT(*) FROM daily_calls").fetchone()[0]==6


def test_pending_call_is_not_silently_reissued(tmp_path):
    store=DailyStore(tmp_path/"results.db")
    store.initialize()
    task=store.task("case","basic","k5")
    assert store.start(task)
    identity=store.call_start(task,"answer","offline","fixture",{"messages":[]})
    assert not store.start(task)
    with store.db() as db:
        assert db.execute("SELECT status FROM daily_calls WHERE call_id=?",(identity,)).fetchone()[0]=="running"
