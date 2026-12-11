"""复用 v17 冻结卡池验证项目匹配修复，不重复提取、不覆盖试跑回答。"""
from pathlib import Path
import argparse
import json
import sqlite3
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from scripts.daily_memory_store import DailyStore,save_json,digest,dumps
from scripts.daily_memory_reporting import _readonly,report
from scripts.run_daily_memory_eval import basic_cases,run_answers,emit,SCOPE
from scripts.daily_memory_repair_report import repair_report
from scripts.replay_daily_memory_v2 import OLD

SOURCE=ROOT/"data/evals/daily-memory-20261018-v3"
OUTPUT=ROOT/"data/evals/daily-memory-20261018-v4"


def copy_tasks(store,suites):
    placeholders=",".join("?" for _ in suites)
    with _readonly(SOURCE/"results.db") as original:
        original.row_factory=sqlite3.Row
        rows=[dict(row) for row in original.execute("SELECT * FROM daily_tasks WHERE suite IN ("+placeholders+")",suites)]
    with store.db() as db:
        for row in rows:
            if row["status"] not in {"completed","failed"}:
                raise RuntimeError("上游任务未完成，不能复用："+row["task_id"])
            data=json.loads(row["result_json"] or "{}")
            data["reused_task_from"]={"dataset_id":"daily-memory-jev-v3","task_id":row["task_id"]}
            if data.get("runtime_path"):
                data["runtime_path"]=str(OUTPUT/Path(data["runtime_path"]).relative_to(SOURCE))
            row["result_json"]=dumps(data)
            db.execute("INSERT OR IGNORE INTO daily_tasks("+",".join(row)+") VALUES("+",".join("?" for _ in row)+")",tuple(row.values()))


def prepare():
    original=json.loads((SOURCE/"dataset.json").read_text(encoding="utf-8"))
    definition={**original,"dataset_id":"daily-memory-jev-v4","version":"4.0.0",
        "title":"日常记忆 · 来源修复与项目召回","name":"日常记忆 · 来源修复与项目召回",
        "comparison":{**original["comparison"],"card_pool_from":"daily-memory-jev-v3",
            "retrieval_version":"explicit-project-v1","upstream_cost_not_rebilled":True}}
    definition.pop("content_hash",None);definition["content_hash"]=digest(definition)
    OUTPUT.mkdir(parents=True,exist_ok=True)
    path=OUTPUT/"dataset.json"
    if path.exists() and json.loads(path.read_text(encoding="utf-8"))["content_hash"]!=definition["content_hash"]:
        raise ValueError("不能覆盖冻结问题或候选库协议")
    save_json(path,definition)
    for source in [SOURCE/"pool/runtime.db",*sorted((SOURCE/"sources").glob("*/runtime.db"))]:
        target=OUTPUT/source.relative_to(SOURCE)
        target.parent.mkdir(parents=True,exist_ok=True)
        if not target.exists():
            with _readonly(source) as src,sqlite3.connect(target) as dst:src.backup(dst)
    manifest=json.loads((SOURCE/"pool/pool-manifest.json").read_text(encoding="utf-8"))
    manifest["runtime_path"]=str(OUTPUT/"pool/runtime.db")
    manifest["reused_from"]=str(SOURCE/"pool/pool-manifest.json")
    for entry in manifest["cases"]:
        entry["source_path"]=str(OUTPUT/Path(entry["source_path"]).relative_to(SOURCE))
    save_json(OUTPUT/"pool/pool-manifest.json",manifest)
    store=DailyStore(OUTPUT/"results.db");store.initialize()
    copy_tasks(store,("extraction","source","calibration"))
    run=OUTPUT/"run.json"
    if not run.exists():save_json(run,{"run_id":OUTPUT.name,"status":"running","config":{
        "ks":[0,5,10,15,20,30],"source_run":str(SOURCE),"production_recall_limit":3}})
    return definition,store


from agent.types.eval.answer_daily_memory_repair import AnswerDailyMemoryRepairConfig
_CONFIG = AnswerDailyMemoryRepairConfig()

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phase",choices=["prepare","answers","audit","report"],default="prepare")
    parser.add_argument("--workers",type=int,default=_CONFIG.workers)
    args=parser.parse_args()
    definition,store=prepare()
    if args.phase=="answers":
        from scripts.golden_memory_runtime import rank_case_cards
        from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
        from agent.core.memory.retrieval_terms import _entity_match
        from agent.types.memory.review_scheduler import MemoryScheduleConfig
        import time
        runtime=RuntimeStorage.open(OUTPUT/"pool/runtime.db",memory_schedule_config=MemoryScheduleConfig(automatic=_CONFIG.main_automatic))
        checks=[]
        for case in basic_cases(definition)[:20]:
            ranked=rank_case_cards(runtime,SCOPE,case["question"],int(time.time()*1000))
            matches=[card for card in ranked if _entity_match(card.card,case["question"])]
            valid=not matches or _entity_match(ranked[0].card,case["question"])
            checks.append({"case_id":case["case_id"],"matching_project_cards":len(matches),"passed":valid})
        save_json(OUTPUT/"project-ranking-gate.json",{"checks":checks,"passed":all(row["passed"] for row in checks)})
        if not all(row["passed"] for row in checks):raise ValueError("项目匹配排序门禁未通过，不发送模型请求")
        cases=basic_cases(definition)
        run_answers(OUTPUT,cases[:20],store,args.workers)
        emit("answer_pilot_complete",cases=20)
        run_answers(OUTPUT,cases[20:],store,args.workers)
    if args.phase=="audit":
        from scripts.daily_memory_audit import audit_coverage
        copy_tasks(store,("extraction_audit",))
        audit_coverage(OUTPUT,definition,store)
    if args.phase!="prepare":
        report(OUTPUT)
        repair_report(OUTPUT,OLD)
    emit("phase_complete",phase=args.phase,usage=store.usage())


if __name__=="__main__":main()
