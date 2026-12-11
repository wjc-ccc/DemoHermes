"""从模型原响应、校验与提交记录分别统计损失，不用最终空卡反推原因。"""
from collections import Counter
import json
from pathlib import Path
import sqlite3
from scripts.daily_memory_store import save_json,digest
from scripts.daily_memory_reporting import safe_name,_readonly


def source_stats(folder,cases):
    rows=[]
    for case in cases:
        path=folder/"sources"/safe_name(case["case_id"])/"runtime.db"
        row={"case_id":case["case_id"],"kind":case["kind"],"proposals":0,"invalid_items":0,
            "locally_accepted":0,"locally_rejected":0,"committed":0,"active_cards":0,
            "validation_reasons":Counter(),"commit_rejections":Counter(),"warnings":Counter()}
        if not path.exists():
            row["source_status"]="missing"
            rows.append(row);continue
        with _readonly(path) as db:
            raw_turns=[json.loads(raw) for raw, in db.execute("SELECT turn_json FROM turns ORDER BY sequence_no")]
            messages=[tuple(values) for values in db.execute("SELECT message_id,role,content_text,created_at FROM messages ORDER BY message_id")]
            tools=[]
            names = {item[1] for item in db.execute("PRAGMA table_info(tool_calls)")}
            if "tool_call_json" in names:
                for raw, in db.execute("SELECT tool_call_json FROM tool_calls ORDER BY tool_call_id"):
                    tool=json.loads(raw)
                    tools.append({key:tool.get(key) for key in ("tool_call_id","tool_name","arguments","result_text","error","status","created_at","finished_at")})
            else:
                for row in db.execute(
                    "SELECT tool_call_id,tool_name,arguments_json,json_extract(result_json,'$.text'),error_text,status,created_at,finished_at "
                    "FROM tool_calls ORDER BY tool_call_id"):
                    tools.append(dict(zip(
                        ("tool_call_id","tool_name","arguments","result_text","error","status","created_at","finished_at"),
                        (row[0], row[1], json.loads(row[2] or "{}"), row[3], row[4], row[5], row[6], row[7]))))
            row["source_hash"]=digest({"messages":messages,"tools":tools})
            row["source_turns"]=len(raw_turns)
            row["active_cards"]=db.execute("SELECT COUNT(*) FROM memory_cards WHERE status='active'").fetchone()[0]
            row["stored_cards"]=db.execute("SELECT COUNT(*) FROM memory_cards").fetchone()[0]
            row["card_kinds"]=dict(db.execute("SELECT kind,COUNT(*) FROM memory_cards WHERE status='active' GROUP BY kind"))
            jobs=db.execute("SELECT status,result_json FROM jobs WHERE job_type='memory.extract'").fetchall()
            row["source_status"]="completed" if jobs and all(status=="completed" for status,_ in jobs) else "failed_or_incomplete"
            for _,raw in jobs:
                if not raw:continue
                review=json.loads(raw).get("review",{})
                row["proposals"]+=len(review.get("proposals",[]))
                row["invalid_items"]+=len(review.get("extraction_issues",[]))
                row["locally_accepted"]+=sum(v["accepted"] for v in review.get("validations",[]))
                row["locally_rejected"]+=sum(not v["accepted"] for v in review.get("validations",[]))
                row["committed"]+=len(review.get("user_items",[]))
                for validation in review.get("validations",[]):
                    if not validation["accepted"]:row["validation_reasons"].update(validation["validation_codes"])
                    row["warnings"].update(code for code in validation["validation_codes"] if code.startswith("warning:"))
                accepted={v["proposal_id"] for v in review.get("validations",[]) if v["accepted"]}
                for trace in review.get("trace",{}).get("items",[]):
                    if trace.get("proposal_id") in accepted and trace["decision"]=="rejected":
                        row["commit_rejections"].update(code for code in trace["runtime"]["validation_codes"]
                            if code!="accepted" and not code.startswith("warning:"))
        rows.append(row)
    totals={key:sum(row[key] for row in rows) for key in
        ("proposals","invalid_items","locally_accepted","locally_rejected","committed","active_cards")}
    totals["stored_cards"]=sum(row.get("stored_cards",0) for row in rows)
    for key in ("validation_reasons","commit_rejections","warnings","card_kinds"):
        aggregate=Counter()
        for row in rows:aggregate.update(row.get(key,{}))
        totals[key]=dict(aggregate)
    totals["empty_cases"]=sum(not row["active_cards"] for row in rows)
    totals["failed_or_incomplete_cases"]=sum(row["source_status"]!="completed" for row in rows)
    return {"totals":totals,"cases":rows}


def repair_report(output,old):
    output,old=Path(output),Path(old)
    dataset=json.loads((output/"dataset.json").read_text(encoding="utf-8"))
    cases=[case for case in dataset["cases"] if "source_case" not in case and case.get("kind") in
        {"requirement","correction","positive","negative","transient"}]
    before,after=source_stats(old,cases),source_stats(output,cases)
    old_by_id={row["case_id"]:row for row in before["cases"]}
    paired=[row["case_id"] for row in after["cases"] if row.get("source_hash") and row["source_hash"]==old_by_id[row["case_id"]].get("source_hash")]
    analysis=json.loads((output/"report.json").read_text(encoding="utf-8"))["analysis"]
    result={"before":before,"after":after,"paired_cases":paired,
        "unpaired_cases":[case["case_id"] for case in cases if case["case_id"] not in paired],
        "basic_subsets":analysis["basic_subsets"],"extraction_subsets":analysis["extraction_subsets"],
        "source_pairing_rule":"实际消息ID、角色、正文、时间及工具名、参数、结果、状态一致；不把旧scope中的空弃用字段或运行时Trace当作历史内容变化",
        "caveats":["成对案例复用同一来源；重新执行的来源单列",
            "模型输入还移除了引文全文和重复经验字段，收益不能全部归因于提取数量",
            "控制题不强求保存上次临时细节，主要检查禁止断言和错误持久化",
            "警告不是语义正确证明，便宜模型的一次评分仍可能误判"]}
    save_json(output/"repair-comparison.json",result)
    return result
