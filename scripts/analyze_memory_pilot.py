"""从已保存证据定位卡片损失阶段，并审计真实反馈是否支持成熟度变化。"""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import sqlite3


# 这是附加的要求/做法维度，不替换冻结题库的完整正确率；一次任务要求不称为永久偏好。
REQUIREMENT_FACTS={
    "memory:python_env_02:cp1":{"environment_scope"},
    "memory:python_env_02:cp2":{"f3","f4","python_target"},
    "memory:python_env_02:cp3":set(),
    "memory:code_debug_02:cp1":{"f3"},
    "memory:code_debug_02:cp2":{"f1","f2","f3","f4"},
    "memory:code_debug_02:cp3":set(),
    "memory:feishu_revision_03:cp1":{"retention_days"},
    "memory:feishu_revision_03:cp2":{"f2","f3","retention_days"},
    "memory:feishu_revision_03:cp3":{"retention_days"},
    "memory:email_handling_01:cp1":{"draft_first"},
    "memory:email_handling_01:cp2":{"f2","attach_logs"},
    "memory:email_handling_01:cp3":{"f1"},
    "memory:script_supervision_02:cp1":{"no_restart"},
    "memory:script_supervision_02:cp2":set(),
    "memory:script_supervision_02:cp3":{"resume_limit"},
}


def analyze(output):
    output=Path(output)
    connection=sqlite3.connect((output/"results.db").resolve().as_uri()+"?mode=ro",uri=True)
    connection.row_factory=sqlite3.Row
    config=json.loads(connection.execute("SELECT config_json FROM eval_runs").fetchone()[0])
    cases=[dict(row) for row in connection.execute("SELECT * FROM eval_cases ORDER BY case_id")]
    questions={row[0]:json.loads(row[1]) for row in connection.execute("SELECT question_id,question_json FROM questions")}
    tasks=[dict(row) for row in connection.execute("SELECT t.*,s.status score_status,s.correct,s.semantic_json FROM eval_tasks t LEFT JOIN eval_scores s ON t.task_id=s.task_id AND s.version=? WHERE requested_k IS NOT NULL",(config["scorer"],))]
    connection.close()
    by_case={(task["case_id"],task["requested_k"]):task for task in tasks}
    case_analysis=[]
    snapshots=Counter()
    unique_cards={}
    seen_trace_items=set()
    proposal_decisions=Counter()
    rejection_codes=Counter()
    actual_feedback=[]
    independent_uses={}
    for case in cases:
        coverage=json.loads(case["coverage_json"] or "{}")
        required={fact["id"] for fact in questions[case["question_id"]]["required_facts"]}
        all_facts={fact["id"]:fact for fact in coverage.get("all_cards",{}).get("facts",[])}
        maximum=coverage.get("selected",{}).get("30",{}).get("facts",[])
        selected_facts={fact["id"]:fact for fact in maximum}
        task=by_case.get((case["case_id"],30),{})
        semantic=json.loads(task.get("semantic_json") or "{}")
        answer_facts={fact["id"]:fact for fact in semantic.get("facts",[])}
        stages=Counter()
        for identity in required:
            if identity not in all_facts or all_facts[identity].get("status")=="uncertain":
                stages["unknown"]+=1
            elif all_facts[identity]["status"]!="present":
                stages["extraction_gap"]+=1
            elif selected_facts.get(identity,{}).get("status")!="present":
                stages["retrieval_gap"]+=1
            elif task.get("score_status")!="known":
                stages["answer_score_unknown"]+=1
            elif answer_facts.get(identity,{}).get("status")!="present":
                stages["application_gap"]+=1
            else:
                stages["supported_answer"]+=1
        case_analysis.append({"case_id":case["case_id"],"variant":case["variant"],"status":case["status"],
            "required_facts":len(required),"max_k_loss_stages":dict(stages),
            "candidate_count":len(json.loads(case["ranking_json"] or "[]")),
            "actual_k30":task.get("actual_k"),"complete_correct_k30":task.get("correct") if task.get("score_status")=="known" else None})
        if case["seed_path"]:
            db=sqlite3.connect(Path(case["seed_path"]).resolve().as_uri()+"?mode=ro",uri=True)
            for row in db.execute("SELECT card_id,kind,content FROM memory_cards WHERE status='active'"):
                snapshots[row[1]]+=1
                unique_cards[(case["raw_hash"],row[0])]=row[1]
            for row in db.execute("SELECT id,decision,runtime_json FROM trace_items"):
                key=(case["raw_hash"],row[0])
                if key in seen_trace_items:
                    continue
                seen_trace_items.add(key)
                proposal_decisions[row[1]]+=1
                if row[1]=="rejected":
                    rejection_codes.update(code for code in json.loads(row[2]).get("validation_codes",[]) if code!="accepted")
            db.close()
    for task in tasks:
        if not task.get("runtime_path") or task["status"] not in {"answered","failed"}:
            continue
        db=sqlite3.connect(Path(task["runtime_path"]).resolve().as_uri()+"?mode=ro",uri=True)
        db.row_factory=sqlite3.Row
        for row in db.execute("SELECT card_id,kind,used_count,judge_count,effective_count,helpful_count,harmful_count,recall_enabled FROM memory_cards WHERE used_count>0"):
            card=dict(row)
            card.update(task_id=task["task_id"],case_id=task["case_id"],requested_k=task["requested_k"],
                maturity=(row["helpful_count"]-row["harmful_count"])/(row["helpful_count"]+row["harmful_count"]+3))
            actual_feedback.append(card)
            independent_uses.setdefault((task["raw_hash"],row["id"]),set()).add(task["question_id"])
        db.close()
    tiers=[]
    for k in config["tiers"]:
        values=[task for task in tasks if task["requested_k"]==k]
        facts=Counter()
        requirements=Counter()
        for task in values:
            relevant=REQUIREMENT_FACTS.get(task["question_id"],set())
            if task.get("score_status")=="known":
                annotations=json.loads(task["semantic_json"] or "{}").get("facts",[])
                facts.update(fact["status"] for fact in annotations)
                requirements.update(fact["status"] for fact in annotations if fact["id"] in relevant)
            elif task["status"] in {"answered","failed"}:
                requirements["unscored_or_failed"]+=len(relevant)
        tiers.append({"requested_k":k,"answered":sum(task["status"]=="answered" for task in values),
            "complete_correct":sum(task.get("score_status")=="known" and task.get("correct")==1 for task in values),
            "score_unknown":sum(task["status"]=="answered" and task.get("score_status")!="known" for task in values),
            "atomic_facts":dict(facts),"requirements_and_actions":dict(requirements),
            "actual_k":dict(Counter(str(task["actual_k"]) for task in values if task["actual_k"] is not None))})
    result={"tiers":tiers,"case_analysis":case_analysis,
        "requirement_fact_ids":{key:sorted(value) for key,value in REQUIREMENT_FACTS.items()},
        "max_k_fact_loss_stages":dict(sum((Counter(case["max_k_loss_stages"]) for case in case_analysis),Counter())),
        "card_kinds_across_snapshots":dict(snapshots),"unique_cards_by_source_and_id":dict(Counter(unique_cards.values())),
        "extraction_validation":{"unique_trace_decisions":dict(proposal_decisions),
            "rejection_code_occurrences":dict(rejection_codes),
            "note":"按来源时间线和trace item去重；一张拒绝卡可同时包含多种原因。"},
        "lifecycle":{"feedback_card_observations":len(actual_feedback),
            "maturity_changed":sum(card["maturity"]!=0 for card in actual_feedback),
            "disabled_cards_in_answer_copies":sum(not card["recall_enabled"] for card in actual_feedback),
            "max_distinct_question_ids_per_card":max(map(len,independent_uses.values()),default=0),
            "used_count_distribution":dict(Counter(str(card["used_count"]) for card in actual_feedback)),
            "judge_count_distribution":dict(Counter(str(card["judge_count"]) for card in actual_feedback)),
            "observations":actual_feedback,
            "interpretation":"不同K副本的同题观察不相加；纯问答无后续验收时effect未知，不能伪造升级或淘汰。"}}
    (output/"analysis.json").write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding="utf-8")
    lines=["# 卡片数量、信息损失与生命周期审计","", "| 请求卡数 | 已回答 | 完整正确 | 评分未知 | 原子事实状态 | 已证实要求/做法 | 实际卡数分布 |", "| ---: | ---: | ---: | ---: | --- | --- | --- |"]
    for row in tiers:
        lines.append(f"| {row['requested_k']} | {row['answered']} | {row['complete_correct']} | {row['score_unknown']} | {row['atomic_facts']} | {row['requirements_and_actions']} | {row['actual_k']} |")
    lines.extend(["", "“要求/做法”是附加的人工分类维度，不替换冻结的完整正确率，也不将任务要求当作永久偏好；对应事实ID保存在 analysis.json。", "",
        "最大召回档的逐事实损失阶段："+str(result["max_k_fact_loss_stages"]),"",
        "独立卡片类别（按来源时间线及卡ID去重）："+str(result["unique_cards_by_source_and_id"]),"",
        "提取校验："+json.dumps(result["extraction_validation"],ensure_ascii=False),"",
        "生命周期："+json.dumps({key:value for key,value in result["lifecycle"].items() if key!="observations"},ensure_ascii=False),"",
        "阶段归因使用经引文核验的模型审计，未知保留；这不是人工完备标注。"])
    (output/"analysis.md").write_text("\n".join(lines)+"\n",encoding="utf-8")
    return result


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",type=Path,default=Path("data/evals/golden-memory-20261016-v1"))
    result=analyze(parser.parse_args().output)
    print(json.dumps({"tiers":result["tiers"],"loss_stages":result["max_k_fact_loss_stages"]},ensure_ascii=False))
