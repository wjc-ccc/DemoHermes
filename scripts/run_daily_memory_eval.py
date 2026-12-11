"""日常记忆测评：真实模型、隔离工具、共享真实卡库和独立反馈分支。"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, replace
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import time

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))

from agent.types.memory.review_scheduler import MemoryScheduleConfig
from agent.types.memory.experience import MemoryExperienceConfig, experience_model_key
from agent.core.memory.memory_embedding import ArkEmbedding
from agent.core.memory.memory_embedding_worker import MemoryEmbeddingWorker
from agent.core.model.doubao import DoubaoModel
from agent.core.provider import build_experience_judge
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.types.memory.scope import IdentityScope
from scripts.daily_memory_cases import build_cases, DATASET_ID
from scripts.daily_memory_calibration import calibration_cases, judge_calibration
from scripts.daily_memory_store import DailyStore, AuditedModel, AuditedHttp, digest, save_json, dumps
from scripts.daily_memory_runtime import run_source_case
from scripts.golden_memory_runtime import answer_once, rank_case_cards, cards_snapshot


SCOPE=IdentityScope(tenant_id="daily-eval",user_id="shared")
from agent.types.eval.run_daily_memory_eval import RunDailyMemoryEvalConfig
_CONFIG = RunDailyMemoryEvalConfig()

KS=_CONFIG.ks
OUTPUT=ROOT/"data/evals/daily-memory-20261017-v1"
GRADE_PROMPT=_CONFIG.grade_prompt


def safe_name(value):
    return value.replace(":","--")


def emit(stage,**values):
    print(json.dumps({"stage":stage,**values},ensure_ascii=False),flush=True)


def parse_json(text):
    return json.loads(re.sub(r"^```(?:json)?\s*|\s*```$","",text.strip()))


def basic_cases(definition):
    return [case for case in definition["cases"] if "source_case" not in case and "world" in case
            and case["kind"] in {"requirement","correction","positive","negative","transient"}]


def prepare(output):
    from scripts.daily_memory_lifecycle import lifecycle_cases
    from scripts.daily_memory_probes import build_display_probe_cases
    cases=build_cases(ROOT/"data/evals/complex-300k-v2-final-answer.db")
    extras=calibration_cases()+lifecycle_cases()+build_display_probe_cases()
    scenarios=[]
    for case in cases:
        if not any(row["scenario_id"]==case["scenario_id"] for row in scenarios):
            scenarios.append({key:case[key] for key in ("scenario_id","category")}|{"title":case["title"].split(" · ")[0]})
    definition={"dataset_id":DATASET_ID,"version":"1.0.0","name":"日常记忆与JEV升退测评",
        "created_at":datetime.now(timezone.utc).isoformat(),"scenarios":scenarios,"cases":cases+extras,
        "basic_case_count":100,"source_turn_count":560,"recall_conditions":list(KS),
        "shared_card_pool":True,"content_hash":digest(cases+extras)}
    output.mkdir(parents=True,exist_ok=True)
    path=output/"dataset.json"
    if path.exists():
        existing=json.loads(path.read_text(encoding="utf-8"))
        if existing["content_hash"]!=definition["content_hash"]:
            raise ValueError("冻结题目发生变化，必须使用新输出目录，不能覆盖旧运行")
        return existing
    save_json(path,definition)
    save_json(output/"run.json",{"run_id":output.name,"status":"prepared","dataset_hash":definition["content_hash"],
        "config":{"model":"doubao/deepseek-v4-flash","ks":list(KS),
                  "workers":3,"max_lifecycle_tasks":144,"answer_retries":0}})
    return definition


def network_services(store,task,*,embedding=False):
    phase="embedding" if embedding else "card_jev"
    client=AuditedHttp(store,task,phase)
    if embedding:
        service=ArkEmbedding.from_env(client=client)
    else:
        service=build_experience_judge()
        if service is not None:
            service._client=client
    if service is None:
        client.close()
        raise ValueError(f"{phase} 配置缺失")
    return service,client


def run_calibrations(output,definition,store):
    for case in [c for c in definition["cases"] if c["kind"].startswith("calibration_")]:
        task=store.task(case["case_id"],"calibration")
        if task["status"] in {"completed","failed"}:
            continue
        if not store.start(task):
            raise RuntimeError("校准存在未确认调用，不能自动重发")
        service,client=network_services(store,task)
        try:
            result=judge_calibration(case,service)
            store.finish(task,result)
            emit("calibration",case=case["case_id"],passed=result["passed"])
        except Exception as exc:
            store.finish(task,{"error":type(exc).__name__,"detail":str(exc)},status="failed")
            raise
        finally:
            client.close()


def run_sources(output,cases,store,workers=_CONFIG.run_sources_workers):
    def execute(case):
        previous=store.task(case["case_id"],"extraction")
        if previous["status"] in {"completed","failed"}:
            emit("source_preserved",case=case["case_id"],status=previous["status"])
            return previous["status"]
        storage=RuntimeStorage.open(output/"sources"/safe_name(case["case_id"])/"runtime.db")
        run_source_case(storage,SCOPE,case,DoubaoModel("deepseek-v4-flash"),store)
        task=store.get(f"{case['case_id']}:extraction:default:0")
        emit("source",case=case["case_id"],status=task["status"])
        return task["status"]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures={pool.submit(execute,case):case for case in cases}
        for future in as_completed(futures):
            try:
                future.result()
            except Exception as exc:
                emit("source_error",case=futures[future]["case_id"],error=type(exc).__name__,detail=str(exc))
                if any(word in str(exc).lower() for word in ("状态未确认","quota","429","余额","额度","timeout")):
                    for queued in futures:
                        queued.cancel()
                    raise


def grade_answer(case,answer,delegate,store,task):
    from scripts.daily_memory_reporting import score_answer
    model=AuditedModel(delegate,store,task,"answer_grading")
    payload={"question":case["question"],"required_facts":case["required_facts"],
             "forbidden_claims":case["forbidden_claims"],"answer":answer}
    response=model.chat([{"role":"system","content":GRADE_PROMPT},{"role":"user","content":dumps(payload)}],max_tokens=_CONFIG.grade_answer_max_tokens)
    return score_answer(case,answer,parse_json(response.text))


def copied_runtime(seed,path,*,config=None):
    path.parent.mkdir(parents=True,exist_ok=True)
    if not path.exists():
        with sqlite3.connect(seed) as source, sqlite3.connect(path) as destination:
            source.backup(destination)
    return RuntimeStorage.open(path,memory_schedule_config=MemoryScheduleConfig(automatic=_CONFIG.copied_runtime_automatic),experience_config=config)


def run_answers(output,cases,store,workers=_CONFIG.run_answers_workers):
    pool_path=output/"pool/runtime.db"
    def execute(case):
        delegate=DoubaoModel("deepseek-v4-flash")
        source=RuntimeStorage.open(pool_path,memory_schedule_config=MemoryScheduleConfig(automatic=_CONFIG.run_answers_execute_automatic))
        ranked=rank_case_cards(source,SCOPE,case["question"],int(time.time()*1000))
        input_cache={}
        for k in KS:
            task=store.task(case["case_id"],"basic",arm=f"k{k}",requested_k=k)
            if task["status"]=="completed":
                result=json.loads(task["result_json"])
                input_cache[result["input_hash"]]=(task,result)
                continue
            if not store.start(task):
                raise RuntimeError("答题任务已失败或完成状态未确认，不自动重抽")
            selected=ranked[:k]
            key=digest({"question":case["question"],"cards":[item.as_dict() for item in selected]})
            if key in input_cache:
                previous,result=input_cache[key]
                result={**result,"requested_k":k,"identical_input":True}
                store.finish(task,result,answer=previous.get("answer") or result["answer"],actual_k=len(selected),reused_from=previous["task_id"])
                continue
            storage=copied_runtime(pool_path,output/"answers"/safe_name(case["case_id"])/f"k{k}.db")
            model=AuditedModel(delegate,store,task,"answer")
            try:
                answer=answer_once(storage,SCOPE,case["question"],selected,model,case_id=task["task_id"],
                                   context_tokens=_CONFIG.run_answers_execute_context_tokens,output_tokens=_CONFIG.run_answers_execute_output_tokens)
                if not answer.result.completed:
                    raise RuntimeError("终答执行失败："+str(answer.result.error))
                # 答案先保存，评分失败不能导致重抽终答。
                captured=answer.trace.model_dump(mode="json") if answer.trace else {}
                result={"input_hash":key,"requested_k":k,"actual_k":len(selected),"identical_input":False,
                    "answer":answer.answer,"cards":[item.as_dict() for item in selected],
                    "ranking":[item.as_dict() for item in ranked],"context":captured.get("builds",[]),
                    "anchor":None,"context_jev":[],"card_jev":[],"feedback":"基础题只记录曝光；效果判断在独立校准和生命周期运行，避免将答对当helpful",
                    "runtime_path":str(storage.db.path),"turn_id":answer.turn_id}
                store.finish(task,result,answer=answer.answer,actual_k=len(selected),status="answered")
                try:
                    result["score"]=grade_answer(case,answer.answer or "",delegate,store,task)
                except Exception as exc:
                    result["score"]={"complete_correct":None,"error":type(exc).__name__,"reason":"评分失败，原回答保留，不重抽"}
                store.finish(task,result,answer=answer.answer,actual_k=len(selected))
                previous=store.get(task["task_id"])
                input_cache[key]=(previous,result)
                emit("answer",case=case["case_id"],k=k,actual_k=len(selected),correct=result["score"].get("complete_correct"))
            except Exception as exc:
                store.finish(task,{"input_hash":key,"error":type(exc).__name__,"detail":str(exc),"cards":[item.as_dict() for item in selected]},
                             actual_k=len(selected),status="failed")
                emit("answer_error",case=case["case_id"],k=k,error=type(exc).__name__)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures=[pool.submit(execute,case) for case in cases]
        for future in as_completed(futures):
            future.result()


def all_cards(storage):
    cards,offset=[],0
    while True:
        batch=storage.memory.search(SCOPE,"",limit=100,offset=offset)
        cards.extend(batch)
        if len(batch)<100:
            return cards
        offset+=len(batch)


def embed_shared_pool(output,store):
    task=store.task("shared-card-pool","embedding")
    if task["status"] in {"completed","failed"}:
        return
    if not store.start(task):
        raise RuntimeError("共享卡池向量请求完成状态未确认")
    storage=RuntimeStorage.open(output/"pool/runtime.db",memory_schedule_config=MemoryScheduleConfig(automatic=_CONFIG.embed_shared_pool_automatic))
    embedding,client=network_services(store,task,embedding=True)
    maintenance=MemoryEmbeddingWorker(storage,embedding=embedding,config=MemoryExperienceConfig())
    passes=[]
    try:
        for _ in range(100):
            result=maintenance.run_once(SCOPE)
            passes.append(asdict(result))
            if result.errors or not result.embedded:
                break
        store.finish(task,{"passes":passes,"runtime_path":str(storage.db.path),
            "cached_experience_count":sum(bool(c.metadata.get("embedding")) for c in all_cards(storage))},
            status="failed" if any(row["errors"] for row in passes) else "completed")
    finally:
        client.close()


def maintain_seed(storage,spec,store):
    task=store.task(spec["case_id"],"seed_maintenance")
    if task["status"] in {"completed","failed"}:
        return json.loads(task["result_json"])
    if not store.start(task):
        raise RuntimeError("向量缓存完成状态未确认，不重复请求")
    config=MemoryExperienceConfig()
    embedding,embedding_client=network_services(store,task,embedding=True)
    maintenance=MemoryEmbeddingWorker(storage,embedding=embedding,config=config)
    passes=[]
    try:
        for _ in range(12):
            result=maintenance.run_once(SCOPE)
            passes.append(asdict(result))
            if result.errors or not result.embedded:
                break
        cache_pass=MemoryEmbeddingWorker(storage,embedding=embedding,config=config).run_once(SCOPE)
        cards=[card.model_dump(mode="json") for card in all_cards(storage)]
        result={"passes":passes,"cards":cards,
                "embedding_cache_reused":cache_pass.embedded==0 and cache_pass.errors==0,
                "experience_count":sum(card["kind"]=="reusable_experience" for card in cards),
                "minimum_experience_cards":spec["minimum_experience_cards"],
                "source_card_shortage":sum(card["kind"]=="reusable_experience" for card in cards)<spec["minimum_experience_cards"],
                "runtime_path":str(storage.db.path)}
        store.finish(task,result)
        return result
    except Exception as exc:
        store.finish(task,{"error":type(exc).__name__,"detail":str(exc)},status="failed")
        raise
    finally:
        embedding_client.close()


def run_lifecycle_branch(output,spec,seed,arm,parameters,store):
    from scripts.daily_memory_runtime import run_execution_turn
    from scripts.daily_memory_tools import make_world
    from scripts.daily_memory_lifecycle import offline_parameter_replay,oracle_usage
    from scripts.golden_memory_runtime import drain_feedback
    from agent.core.storage.sqlite.memory_retrieval import MemoryRetriever
    folder=output/"lifecycles"/safe_name(spec["case_id"])/arm
    folder.mkdir(parents=True,exist_ok=True)
    config=replace(MemoryExperienceConfig(),**parameters)
    storage=copied_runtime(seed,folder/"runtime.db",config=config)
    history_path=folder/"history.json"
    history=json.loads(history_path.read_text(encoding="utf-8")) if history_path.exists() else {
        "case_id":spec["case_id"],"arm":arm,"parameters":parameters,
        "initial_cards":[c.model_dump(mode="json") for c in all_cards(storage)],"events":[],"query_snapshots":[]}
    delegate=DoubaoModel("deepseek-v4-flash")
    for step,case in enumerate(spec["task_cases"],1):
        task=store.task(spec["case_id"],"lifecycle",arm=arm,step=step)
        if task["status"] in {"completed","failed"}:
            continue
        if not store.start(task):
            raise RuntimeError("生命周期任务完成状态未确认，禁止重抽")
        retriever=MemoryRetriever(storage.db,experience_config=config)
        explanation=retriever.explain_recall(SCOPE,case["question"])
        hits=retriever.recall(SCOPE,case["question"])
        before=[c.model_dump(mode="json") for c in all_cards(storage)]
        snapshot={**explanation,"event_count":len(history["events"]),"turn_id":task["task_id"]}
        history["query_snapshots"].append(snapshot)
        shadow=offline_parameter_replay([],history["initial_cards"],[{**snapshot,"event_count":0}])
        shadow_default=next(row for row in shadow["groups"] if row["parameters"]=={"maturity_weight":.5,"minimum_decisive_count":5})
        world=make_world(case)
        result=run_execution_turn(storage,SCOPE,case,world,case["question"],delegate,store,task,hits=hits)
        result.update(parameters=parameters,counts_before=before,ranking=explanation,
            shadow_ranking=shadow_default["snapshots"][0],source_card_shortage=sum(c["kind"]=="reusable_experience" for c in before)<4)
        # 主执行先保存；反馈出错也不能重新生成本轮答案。
        store.finish(task,result,answer=result["answer"],actual_k=len(hits),status="answered")
        judge,http=network_services(store,task)
        try:
            feedback=drain_feedback(storage,judge,experience_model_key(delegate),config=config)
            result["feedback"]=asdict(feedback)
        except Exception as exc:
            result["feedback"]={"error":type(exc).__name__,"detail":str(exc)}
        finally:
            http.close()
        rows=[asdict(j) for j in storage.memory_jobs.list(job_type="reflection") if j.input.get("turn_id")==result["turn_id"]]
        actual_decisions=[]
        for row in rows:
            data=row["input"];judgment=row["result"] or {}
            card=next((c for c in before if c["card_id"]==data["card_id"]),{})
            oracle=oracle_usage(card,result["events"],case,spec)
            event={"event_id":row["id"],"decision_id":row["id"],"event_type":"usage" if row["status"]=="completed" else "exposure",
                "card_id":data["card_id"],"card_revision":data["card_revision"],"turn_id":result["turn_id"],
                "adopted":judgment.get("adopted","unknown"),"effect":judgment.get("effect","unknown"),
                "judged_at":row["completed_at"],"oracle_adopted":oracle["adopted"],"oracle_effect":oracle["effect"]}
            history["events"].append(event)
            actual_decisions.append({**row,"oracle":oracle})
        after=[c.model_dump(mode="json") for c in all_cards(storage)]
        result.update(card_jev=actual_decisions,counts_after=after,
            ranking_after=retriever.explain_recall(SCOPE,case["question"]),
            triggered=[{"card_id":c["card_id"],"reason":"harmful_feedback"} for c in after
                       if c["status"]=="disabled"],
            events_recorded=len(history["events"]))
        history["query_snapshots"][-1]["turn_id"]=result["turn_id"]
        store.finish(task,result,answer=result["answer"],actual_k=len(hits),status="completed" if result["completed"] else "failed")
        save_json(history_path,history)
        emit("lifecycle",case=spec["case_id"],arm=arm,step=step,actual_k=len(hits),decisions=len(rows),
             effects=[(row["result"] or {}).get("effect") for row in actual_decisions])
    replay=offline_parameter_replay(history["events"],history["initial_cards"],history["query_snapshots"])
    save_json(folder/"parameter-replay.json",replay)
    return replay


def run_lifecycles(output,definition,store,*,pilot=False,workers=_CONFIG.run_lifecycles_workers):
    specs=[case for case in definition["cases"] if "source_case" in case]
    if pilot:
        specs=[case for case in specs if case["split"]=="tune" and case["kind"] in {"positive","harmful"}]
    delegate=DoubaoModel("deepseek-v4-flash")
    replays=[]
    grid_path=output/"parameter-selection.json"
    selected=json.loads(grid_path.read_text(encoding="utf-8"))["candidate"] if grid_path.exists() else None
    for split in ("tune","holdout"):
        if split=="holdout" and not pilot:
            if selected is None:
                groups=[]
                for weight in (.25,.5,.75):
                    for minimum in (5,8):
                        params={"maturity_weight":weight,"minimum_decisive_count":minimum}
                        matches=[next(group for group in replay["groups"] if group["parameters"]==params) for replay in replays]
                        groups.append({"parameters":params,"metrics":{key:sum(group["metrics"][key] for group in matches)
                            for key in ("known_positive_disabled","known_harmful_in_top3","known_positive_mrr")}})
                chosen=min(groups,key=lambda group:(group["metrics"]["known_positive_disabled"],group["metrics"]["known_harmful_in_top3"],
                    -group["metrics"]["known_positive_mrr"],abs(group["parameters"]["maturity_weight"]-.5),group["parameters"]["minimum_decisive_count"]))
                selected=chosen["parameters"]
                save_json(grid_path,{"candidate":selected,"groups":groups,"production_parameters_changed":False,
                    "interpretation":"调参场景固定反馈离线重排，留出场景才是真实闭环验证"})
        def execute(spec):
            source_case={**spec["source_case"],"case_id":spec["case_id"]}
            seed=output/"lifecycles"/safe_name(spec["case_id"])/"source/runtime.db"
            storage=RuntimeStorage.open(seed)
            previous=store.task(spec["case_id"],"extraction")
            if previous["status"]=="failed":
                emit("lifecycle_source_failed",case=spec["case_id"])
                return None
            try:
                run_source_case(storage,SCOPE,source_case,delegate,store)
                maintained=maintain_seed(storage,spec,store)
            except Exception as exc:
                emit("lifecycle_source_error",case=spec["case_id"],error=type(exc).__name__,detail=str(exc))
                return None
            if not maintained.get("cards"):
                emit("lifecycle_no_cards",case=spec["case_id"])
                summary=store.task(spec["case_id"],"lifecycle_summary")
                store.finish(summary,{"triggered":False,"trial_status":"not_run","reason":"真实提取没有可用卡片，未补卡或计数"})
                return None
            replay=run_lifecycle_branch(output,spec,seed,"default",{"maturity_weight":.5,"minimum_decisive_count":5},store)
            if split=="holdout" and selected!={"maturity_weight":.5,"minimum_decisive_count":5}:
                run_lifecycle_branch(output,spec,seed,"candidate",selected,store)
            return replay
        with ThreadPoolExecutor(max_workers=workers) as pool:
            observed=list(pool.map(execute,[row for row in specs if row["split"]==split]))
        if split=="tune":
            replays.extend(replay for replay in observed if replay is not None)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",type=Path,default=OUTPUT)
    parser.add_argument("--phase",choices=["prepare","calibration","sources","pool","answers","lifecycle","probes","audit","report","all"],default="prepare")
    parser.add_argument("--workers",type=int,default=_CONFIG.workers)
    parser.add_argument("--limit",type=int)
    parser.add_argument("--pilot",action="store_true")
    args=parser.parse_args()
    definition=prepare(args.output)
    store=DailyStore(args.output/"results.db")
    store.initialize()
    cases=basic_cases(definition)
    if args.pilot:
        scenes={"python_env_02","code_debug_02","email_handling_01","script_supervision_02"}
        cases=[case for case in cases if case["scenario_id"] in scenes]
    if args.limit is not None:
        cases=cases[:args.limit]
    if args.phase=="prepare":
        emit("prepared",cases=len(basic_cases(definition)),source_turns=sum(len(c["turns"]) for c in basic_cases(definition)),conditions=list(KS))
        return 0
    if args.phase in {"calibration","all"}:
        run_calibrations(args.output,definition,store)
    if args.phase in {"sources","all"}:
        run_sources(args.output,cases,store,args.workers)
    if args.phase in {"pool","all"}:
        from scripts.daily_memory_reporting import collect_pool
        collect_pool(args.output,cases,SCOPE)
        if args.phase=="all":
            embed_shared_pool(args.output,store)
    if args.phase in {"answers","all"}:
        run_answers(args.output,cases,store,args.workers)
    if args.phase in {"lifecycle","all"}:
        run_lifecycles(args.output,definition,store,pilot=args.pilot)
    if args.phase in {"probes","all"}:
        from scripts.daily_memory_probes import run_display_probes
        run_display_probes(args.output,DoubaoModel("deepseek-v4-flash"),store)
    if args.phase in {"audit","all"}:
        from scripts.daily_memory_audit import audit_coverage
        audit_coverage(args.output,definition,store)
    from scripts.daily_memory_reporting import report
    result=report(args.output)
    emit("phase_complete",phase=args.phase,usage=store.usage())
    return 0


if __name__=="__main__":
    raise SystemExit(main())
