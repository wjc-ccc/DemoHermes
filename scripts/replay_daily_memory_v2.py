"""复用冻结历史做来源协议修复对照；旧结果只读，执行未完成案例另行标记。"""
from __future__ import annotations
import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
import json
from pathlib import Path
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from agent.core.memory.memory_extractor import MemoryExtractor
from agent.types.memory.review_scheduler import MemoryScheduleConfig
from agent.core.model.doubao import DoubaoModel
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from scripts.daily_memory_store import DailyStore,save_json,digest
from scripts.daily_memory_runtime import source_worker,run_source_case
from scripts.daily_memory_reporting import _readonly,_copy_source_sessions,collect_pool,report
from scripts.run_daily_memory_eval import (SCOPE,basic_cases,safe_name,emit,run_answers,
    embed_shared_pool,run_calibrations,run_lifecycles)

OLD=ROOT/"data/evals/daily-memory-20261017-v1"
OUTPUT=ROOT/"data/evals/daily-memory-20261018-v3"


def prepare(output,old=OLD):
    previous=json.loads((old/"dataset.json").read_text(encoding="utf-8"))
    definition={**previous,"dataset_id":"daily-memory-jev-v3","version":"3.0.0",
        "title":"日常记忆 · 程序来源绑定修复对照","name":"日常记忆 · 程序来源绑定修复对照",
        "comparison":{"previous_dataset":previous["dataset_id"],"source_root":str(old),
            "history_reuse":"完整历史原文重放，不复用旧卡；执行不完整案例重新执行并单列",
            "extractor_version":MemoryExtractor.version,"negative_controls":"20例临时要求单列，不能作为必要持久记忆缺失"}}
    definition.pop("content_hash",None)
    definition["content_hash"]=digest(definition)
    output.mkdir(parents=True,exist_ok=True)
    path=output/"dataset.json"
    if path.exists():
        if json.loads(path.read_text(encoding="utf-8"))["content_hash"]!=definition["content_hash"]:
            raise ValueError("冻结数据已变化，不能覆盖运行")
    else:
        save_json(path,definition)
        save_json(output/"run.json",{"run_id":output.name,"status":"running","dataset_hash":definition["content_hash"],
            "config":{"model":"doubao/deepseek-v4-flash","ks":[0,5,10,15,20,30],
                "source_policy":"reuse_complete_history","extractor_version":MemoryExtractor.version}})
    return definition


def reextract(case,output,store,old=OLD,*,source_path=None,destination_path=None):
    task=store.task(case["case_id"],"extraction")
    if task["status"] in {"completed","failed"}:
        return
    if task["status"]!="pending":
        raise RuntimeError("未确认的提取完成状态不能重发")
    source=source_path or old/"sources"/safe_name(case["case_id"])/"runtime.db"
    storage=RuntimeStorage.open(destination_path or output/"sources"/safe_name(case["case_id"])/"runtime.db")
    with _readonly(source) as db:
        records=db.execute("SELECT turn_json FROM turns ORDER BY sequence_no").fetchall()
        complete=len(records)==len(case["turns"]) and all(json.loads(raw)["completed"] and not json.loads(raw)["interrupted"] for raw, in records)
        if complete:
            _copy_source_sessions(db,storage,SCOPE)
    if not complete:
        emit("fresh_source_required",case=case["case_id"],paired=False)
        run_source_case(storage,SCOPE,case,DoubaoModel("deepseek-v4-flash"),store)
        with store.db() as db:
            row=db.execute("SELECT result_json FROM daily_tasks WHERE task_id=?",(task["task_id"],)).fetchone()
            value=json.loads(row[0]);value["history_reused"]=False;value["paired_comparison"]=False
            db.execute("UPDATE daily_tasks SET result_json=? WHERE task_id=?",(json.dumps(value,ensure_ascii=False),task["task_id"]))
        return
    if not store.start(task):
        raise RuntimeError("提取任务不能重复启动")
    try:
        worker=source_worker(storage,DoubaoModel("deepseek-v4-flash"),store,task)
        storage.review_scheduler.flush_all()
        worker.process_pending()
        jobs=storage.memory_jobs.list(job_type="extract")
        cards=list(storage.memory.search(SCOPE,"",limit=100))
        with storage.db.read() as db:
            reviews=[json.loads(row[0]) for row in db.execute("SELECT result_json FROM jobs WHERE job_type='memory.extract' AND result_json IS NOT NULL")]
        result={"cards":[c.model_dump(mode="json") for c in cards],"jobs":[asdict(j) for j in jobs],
            "reviews":reviews,"runtime_path":str(storage.db.path),"history_reused":True,"paired_comparison":True,
            "old_runtime_path":str(source),"source_turns":len(records)}
        status="completed" if jobs and all(j.status=="completed" for j in jobs) else "failed"
        store.finish(task,result,status=status)
        emit("reextracted",case=case["case_id"],cards=len(cards),status=status,paired=True)
    except Exception as exc:
        store.finish(task,{"error":type(exc).__name__,"detail":str(exc),"runtime_path":str(storage.db.path)},status="failed")
        raise


from agent.types.eval.replay_daily_memory_v2 import ReplayDailyMemoryV2Config
_CONFIG = ReplayDailyMemoryV2Config()

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",type=Path,default=OUTPUT)
    parser.add_argument("--phase",choices=["prepare","sources","pool","answers","audit","calibration","lifecycle","report","all"],default="prepare")
    parser.add_argument("--limit",type=int)
    parser.add_argument("--workers",type=int,default=_CONFIG.workers)
    args=parser.parse_args()
    definition=prepare(args.output)
    store=DailyStore(args.output/"results.db");store.initialize()
    cases=basic_cases(definition)[:args.limit]
    if args.phase in {"sources","all"}:
        # 第一批只核对来源与入库完整性；拒绝或空卡照常保留，不能为了好成绩重抽。
        for batch in (cases[:20],cases[20:]):
            with ThreadPoolExecutor(max_workers=args.workers) as pool:
                list(pool.map(lambda case:reextract(case,args.output,store),batch))
            emit("source_batch_complete",count=len(batch))
    if args.phase in {"pool","all"}:
        manifest=collect_pool(args.output,cases,SCOPE)
        emit("pool",cards=manifest["imported_cards"])
        embed_shared_pool(args.output,store)
    if args.phase in {"answers","all"}:
        run_answers(args.output,cases[:20],store,args.workers)
        run_answers(args.output,cases[20:],store,args.workers)
    if args.phase in {"calibration","all"}:
        run_calibrations(args.output,definition,store)
    if args.phase in {"audit","all"}:
        from scripts.daily_memory_audit import audit_coverage
        audit_coverage(args.output,definition,store)
    if args.phase=="lifecycle":
        run_lifecycles(args.output,definition,store)
    if args.phase!="prepare":
        report(args.output)
    emit("phase_complete",phase=args.phase,usage=store.usage())


if __name__=="__main__":
    main()
