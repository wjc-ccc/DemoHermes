"""从不可重抽的真实测评记录解释收益、失败和生命周期边界。"""
from collections import Counter,defaultdict


def analyze_results(dataset,tasks,calls):
    cases={case["case_id"]:case for case in dataset["cases"]}
    basic=[task for task in tasks if task["suite"]=="basic"]
    baseline={task["case_id"]:task["result"].get("score",{}).get("complete_correct") for task in basic if task["requested_k"]==0}
    arms=[]
    for k in (0,5,10,15,20,30):
        rows=[task for task in basic if task["requested_k"]==k]
        usage=[call for call in calls if call["phase"]=="answer" and call["task_id"] in {task["task_id"] for task in rows}]
        stages=Counter(failure["stage"] for task in rows for failure in task["result"].get("failure_classification",[]))
        arms.append({"k":k,"paired_gain":sum(task["result"].get("score",{}).get("complete_correct") is True and baseline.get(task["case_id"]) is not True for task in rows),
            "paired_regression":sum(task["result"].get("score",{}).get("complete_correct") is not True and baseline.get(task["case_id"]) is True for task in rows),
            "input_tokens":sum(call["input_tokens"] for call in usage if call["input_tokens"] is not None),
            "output_tokens":sum(call["output_tokens"] for call in usage if call["output_tokens"] is not None),
            "failure_fact_stages":dict(stages),
            "selected_cards":sum(len(task["result"].get("cards",[])) for task in rows),
            "cards_mentioning_exact_project":sum(cases[task["case_id"]]["world"]["project"] in card["rendered_content"] for task in rows for card in task["result"].get("cards",[]))})
    audits=[task for task in tasks if task["suite"]=="extraction_audit"]
    subsets=[]
    extraction_subsets=[]
    for name,control in (("persistent",False),("negative_control",True)):
        selected=[task for task in basic if (cases[task["case_id"]].get("kind")=="transient")==control]
        for k in (0,5,10,15,20,30):
            rows=[task for task in selected if task["requested_k"]==k]
            subsets.append({"subset":name,"k":k,"tasks":len(rows),
                "input_tokens":sum(call["input_tokens"] for call in calls if call["phase"]=="answer"
                    and call["task_id"] in {task["task_id"] for task in rows} and call["input_tokens"] is not None),
                "complete_correct":sum(task["result"].get("score",{}).get("complete_correct") is True for task in rows),
                "forbidden_asserted":sum(task["result"].get("score",{}).get("forbidden_asserted",0) for task in rows),
                "no_forbidden_claims":sum(bool(task["result"].get("score",{}).get("forbidden")) and all(
                    row.get("asserted") is False for row in task["result"]["score"]["forbidden"]) for task in rows)})
        rows=[task for task in audits if (cases[task["case_id"]].get("kind")=="transient")==control]
        extraction_subsets.append({"subset":name,"cases":len(rows),"fact_status":dict(Counter(
            fact["status"] for task in rows for fact in task["result"].get("facts",[])))})
    extraction={"audited_cases":len(audits),"status":dict(Counter(task["status"] for task in audits)),
        "fact_status":dict(Counter(fact["status"] for task in audits for fact in task["result"].get("facts",[]))),
        "fully_supported_cases":sum(bool(task["result"].get("facts")) and all(fact["status"]=="supported" for fact in task["result"]["facts"]) for task in audits)}
    chains=[]
    confusions={key:defaultdict(Counter) for key in ("adopted","effect")}
    for spec in [case for case in dataset["cases"] if "source_case" in case]:
        rows=sorted([task for task in tasks if task["suite"]=="lifecycle" and task["case_id"]==spec["case_id"]],key=lambda task:(task["arm"],task["step"]))
        maintenance=next((task["result"] for task in tasks if task["suite"]=="seed_maintenance" and task["case_id"]==spec["case_id"]),{})
        initial=rows[0]["result"].get("counts_before",[]) if rows else maintenance.get("cards",[])
        final=rows[-1]["result"].get("counts_after",[]) if rows else initial
        outcomes=Counter()
        for task in rows:
            for decision in task["result"].get("card_jev",[]):
                prediction=decision["result_json"].get("judgment",{})
                outcomes[prediction.get("effect","missing")]+=1
                for key in confusions:
                    confusions[key][decision.get("oracle",{}).get(key,"missing")][prediction.get(key,"missing")]+=1
        rank_changes=[]
        if rows:
            first={row["card_id"]:row for row in rows[0]["result"].get("ranking",{}).get("candidates",[])}
            last=rows[-1]["result"].get("ranking_after",{}).get("candidates",[])
            for row in last:
                before=first.get(row["card_id"],{})
                rank_changes.append({"card_id":row["card_id"],"initial_score":before.get("score"),"final_score":row.get("score"),
                    "initial_rank":before.get("rank"),"final_rank":row.get("rank"),"helpful_count":row.get("helpful_count"),
                    "harmful_count":row.get("harmful_count"),"initial_exclusion":before.get("exclusion_reason"),"final_exclusion":row.get("exclusion_reason")})
        chains.append({"case_id":spec["case_id"],"kind":spec["kind"],"split":spec["split"],"real_tasks":len(rows),
            "initial_cards":len(initial),"merged_cards":sum(bool(card.get("metadata",{}).get("merged_from")) for card in final),
            "selected_tasks":sum(bool(task["actual_k"]) for task in rows),"effects":dict(outcomes),
            "disabled_cards":[card["card_id"] for card in final if card["status"] == "disabled"],
            "source_card_shortage":maintenance.get("source_card_shortage",True),"rank_changes":rank_changes,
            "interpretation":"未提取到卡片，未补卡" if not initial else "已有卡但未召回，未曝光" if rows and not any(task["actual_k"] for task in rows)
                else "没有合并卡，实际反馈仅验证原子卡" if spec.get("merge_enabled",False) and not any(card.get("metadata",{}).get("merged_from") for card in final)
                else "真实任务与反馈已记录"})
    oracle_versions={decision.get("oracle",{}).get("oracle_version") for task in tasks if task["suite"]=="lifecycle"
        for decision in task["result"].get("card_jev",[])}
    return {"arms":arms,"extraction":extraction,"lifecycle_chains":chains,
        "basic_subsets":subsets,"extraction_subsets":extraction_subsets,
        "real_lifecycle_confusion":{key:{str(label):dict(counts) for label,counts in matrix.items()} for key,matrix in confusions.items()},
        "real_lifecycle_oracle_validity":"not_run" if not oracle_versions else "v3_conservative_parameter_checks"
            if oracle_versions=={"parameter-oracle-v3"} else "provisional_not_accuracy",
        "real_lifecycle_oracle_issues":[
            {"case_id":"lifecycle:harmful:code_debug_01","reason":"环境把preserve_request_id=false设为参数验收通过，但冻结限制仍禁止改变业务request_id语义；观测中的request_id确实变化。参数通过不能作为独立业务效果金标。"},
            {"scope":"mixed_experience_cards","reason":"原参数oracle用来源基线匹配整张卡；含失败步骤和恢复步骤的mixed卡不能据此唯一判定采用哪项建议，原混淆矩阵只留作诊断，不计算准确率。"}]
            if oracle_versions and oracle_versions!={"parameter-oracle-v3"} else [],
        "limitations":["自动语义评分仍有误判，精确引用仅校验引用存在，不能证明语义正确",
            "20个场景内五种任务共享模板，不能视为600个独立场景",
            "同项目名出现率只反映实体命中，不等于语义相关率",
            "参数离线重排仅使用实际已曝光反馈，不能补造其他卡的收益"]}
