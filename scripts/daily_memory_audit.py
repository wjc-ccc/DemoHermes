"""对已冻结卡池独立审计信息覆盖；不参与卡片准入，不改卡或重抽答案。"""
from __future__ import annotations

import json

from agent.core.model.doubao import DoubaoModel
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.types.memory.review_scheduler import MemoryScheduleConfig
from scripts.daily_memory_store import AuditedModel,dumps,save_json


from agent.types.eval.daily_memory_audit import DailyMemoryAuditConfig
_CONFIG = DailyMemoryAuditConfig()

PROMPT=_CONFIG.prompt


def coverage_result(case,cards,raw):
    views={card["card_id"]:card["text"] for card in cards}
    facts=[]
    values=raw.get("facts") if isinstance(raw,dict) else None
    rows={row.get("id"):row for row in values if isinstance(row,dict)} if isinstance(values,list) else {}
    for expected in case["required_facts"]:
        row=rows.get(expected["id"],{})
        status=row.get("status","uncertain")
        if status not in {"supported","missing","uncertain"}:
            status="uncertain"
        values=row.get("supports")
        supports=[entry for entry in values if isinstance(entry,dict)
                  and entry.get("card_id") in views and isinstance(entry.get("quote"),str)
                  and entry["quote"] and entry["quote"] in views[entry["card_id"]]] if isinstance(values,list) else []
        if status=="supported" and not supports:
            status="uncertain"
        facts.append({"id":expected["id"],"status":status,"supports":supports})
    return {"facts":facts,"supported":sum(row["status"]=="supported" for row in facts),
            "missing":sum(row["status"]=="missing" for row in facts),"uncertain":sum(row["status"]=="uncertain" for row in facts),
            "note":"独立测评覆盖审计，不是生产准入复核，不改变卡片或成熟度"}


def classify_failures(result,answer):
    selected={card.get("card_id") for card in answer.get("cards",[])}
    scored={row["id"]:row for row in answer.get("score",{}).get("facts",[])}
    failures=[]
    for fact in result["facts"]:
        if scored.get(fact["id"],{}).get("status")=="present":
            continue
        support_ids={support["card_id"] for support in fact["supports"]}
        stage=("negative_control_not_persistence_target" if result.get("persistence_target") is False
               else "source_execution_or_extraction_failed" if result.get("source_status") not in {"completed","partial"}
               else "extraction_missing" if fact["status"]=="missing"
               else "coverage_uncertain" if fact["status"]!="supported"
               else "retrieval_missing" if not support_ids.issubset(selected)
               else "answer_use_failed")
        failures.append({"fact_id":fact["id"],"stage":stage})
    return failures


def audit_coverage(output,definition,store):
    from scripts.run_daily_memory_eval import basic_cases,SCOPE,parse_json
    manifest=json.loads((output/"pool/pool-manifest.json").read_text(encoding="utf-8"))
    if len(manifest["cases"])!=100:
        raise ValueError("共享卡池尚未完成100例装配，不能用试跑池审计全量")
    pool=RuntimeStorage.open(output/"pool/runtime.db",memory_schedule_config=MemoryScheduleConfig(automatic=_CONFIG.audit_coverage_automatic))
    entries={row["case_id"]:row for row in manifest["cases"]}
    for case in basic_cases(definition):
        task=store.task(case["case_id"],"extraction_audit")
        if task["status"] in {"completed","failed"}:
            result=json.loads(task["result_json"])
        else:
            if not store.start(task):
                raise RuntimeError("覆盖审计调用完成状态未确认，不自动重发")
            entry=entries[case["case_id"]]
            cards=[]
            for item in entry["cards"]:
                card=pool.memory.get(item["card_id"])
                text="\n".join(str(getattr(card,key,None) or "") for key in
                    ("content","applicability","action","outcome","limitations"))
                cards.append({"card_id":card.card_id,"text":text})
            if not cards:
                raw={"facts":[{"id":fact["id"],"status":"missing","supports":[]} for fact in case["required_facts"]]}
            else:
                model=AuditedModel(DoubaoModel("deepseek-v4-flash"),store,task,"extraction_audit")
                payload={"question":case["question"],"required_facts":case["required_facts"],"cards":cards}
                try:
                    response=model.chat([{"role":"system","content":PROMPT},{"role":"user","content":dumps(payload)}],max_tokens=_CONFIG.audit_coverage_max_tokens)
                    raw=parse_json(response.text)
                except Exception as exc:
                    store.finish(task,{"error":type(exc).__name__},status="failed")
                    continue
            result=coverage_result(case,cards,raw)
            result["persistence_target"]=case["kind"]!="transient"
            result["source_status"]=entry["status"]
            result["cards"]=cards
            store.finish(task,result)
        if "facts" not in result:
            continue
        with store.db() as db:
            answers=[dict(row) for row in db.execute("SELECT task_id,result_json FROM daily_tasks WHERE case_id=? AND suite='basic' AND status='completed'",(case["case_id"],))]
        for answer in answers:
            data=json.loads(answer["result_json"])
            data["extraction_coverage"]=result
            data["failure_classification"]=classify_failures(result,data)
            with store.db() as db:
                db.execute("UPDATE daily_tasks SET result_json=? WHERE task_id=?",(dumps(data),answer["task_id"]))
    with store.db() as db:
        statuses={row["status"]:row["n"] for row in db.execute("SELECT status,COUNT(*) n FROM daily_tasks WHERE suite='extraction_audit' GROUP BY status")}
    save_json(output/"coverage-audit.json",{"mode":"independent-evaluation-only","changes_card_admission":False,
        "pool_content_hash":manifest["content_hash"],"task_status":statuses,
        "status":"complete" if statuses.get("completed")==100 else "complete_with_failures"})
