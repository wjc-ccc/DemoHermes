"""待安排标记跨会话、重启、手动模式仍保持固定边界。"""
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.types.memory.review_scheduler import MemoryScheduleConfig
from agent.types.memory.scope import IdentityScope
from tests.memory.minimal_fixtures import turn


def test_hundred_turns_form_twenty_jobs_without_duplicate_sources(tmp_path):
    storage=RuntimeStorage.open(tmp_path/"agent.db");scope=IdentityScope(user_id="alice")
    records=[turn(storage,scope,finished=1000+n)[0] for n in range(100)]
    jobs=storage.memory_jobs.list(job_type="extract")
    assert len(jobs)==20 and len({t for j in jobs for t in j.input["turn_ids"]})==100


def test_manual_mode_only_flushes_explicitly_after_restart(tmp_path):
    cfg=MemoryScheduleConfig(automatic=False)
    storage=RuntimeStorage.open(tmp_path/"agent.db",memory_schedule_config=cfg);scope=IdentityScope(user_id="alice")
    for _ in range(8): turn(storage,scope,finished=1000)
    storage=RuntimeStorage.open(storage.db.path,memory_schedule_config=cfg)
    assert storage.review_scheduler.flush_due(now=999999999)==0 and not storage.memory_jobs.list()
    assert storage.review_scheduler.flush_all()==1
    assert len(storage.memory_jobs.list()[0].input["turn_ids"])==8
