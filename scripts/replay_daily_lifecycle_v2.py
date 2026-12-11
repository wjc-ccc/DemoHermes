"""冻结修复后的独立业务验收规则，复用完整历史，只重跑新使用任务。"""
from pathlib import Path
import json
import sys
from concurrent.futures import ThreadPoolExecutor

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from scripts.daily_memory_lifecycle import lifecycle_cases
from scripts.daily_memory_store import DailyStore,save_json,digest
from scripts.replay_daily_memory_v2 import OLD,reextract
from scripts.run_daily_memory_eval import run_lifecycles,safe_name,emit
from scripts.daily_memory_reporting import report

OUTPUT=ROOT/"data/evals/daily-memory-20261018-lifecycle-v2"


from agent.types.eval.replay_daily_lifecycle_v2 import ReplayDailyLifecycleV2Config
_CONFIG = ReplayDailyLifecycleV2Config()

def main():
    cases=lifecycle_cases()
    definition={"dataset_id":"daily-memory-lifecycle-v2","version":"2.0.0","title":"生命周期 · 业务验收修复对照",
        "cases":cases,"basic_case_count":0,"oracle_version":"parameter-oracle-v2",
        "scenarios":[{"scenario_id":case["scenario_id"],"title":case["scenario_id"],"category":"生命周期"} for case in cases],
        "source_turn_count":sum(len(case["source_case"]["turns"]) for case in cases)}
    definition["content_hash"]=digest(definition)
    OUTPUT.mkdir(parents=True,exist_ok=True)
    frozen=OUTPUT/"dataset.json"
    if frozen.exists() and json.loads(frozen.read_text(encoding="utf-8"))["content_hash"]!=definition["content_hash"]:
        raise ValueError("生命周期冻结规则变化，禁止覆盖旧运行")
    save_json(frozen,definition)
    save_json(OUTPUT/"run.json",{"run_id":OUTPUT.name,"status":"running","config":{"oracle_version":definition["oracle_version"]}})
    store=DailyStore(OUTPUT/"results.db");store.initialize()
    def seed(spec):
        case={**spec["source_case"],"case_id":spec["case_id"]}
        reextract(case,OUTPUT,store,source_path=OLD/"lifecycles"/safe_name(spec["case_id"])/"source/runtime.db",
            destination_path=OUTPUT/"lifecycles"/safe_name(spec["case_id"])/"source/runtime.db")
    with ThreadPoolExecutor(max_workers=_CONFIG.main_max_workers) as pool:
        list(pool.map(seed,cases))
    run_lifecycles(OUTPUT,definition,store,workers=3)
    report(OUTPUT)
    emit("lifecycle_complete",usage=store.usage())


if __name__=="__main__":
    main()
