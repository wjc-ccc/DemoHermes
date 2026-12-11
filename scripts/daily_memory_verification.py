"""核验已保存的真实请求和隔离分支；不会调用模型或修改卡片。"""
from __future__ import annotations

from collections import Counter,defaultdict
import hashlib
import json
from pathlib import Path
import sqlite3

from scripts.daily_memory_store import save_json
from scripts.golden_memory_runtime import CARD_ONLY_SYSTEM


def verify_answer_request(case,result,request,*,card_placement="system"):
    cards=result.get("cards",[])
    entries=[f"[card:{card['card_id']}; revision={card['card_revision']}; kind={card['kind']}]\n{card['rendered_content']}" for card in cards]
    block="<retrieved-cards>\n以下是当前问题检索到的完整记忆卡片。\n\n"+"\n\n".join(entries)+"\n</retrieved-cards>" if entries else None
    expected=[{"role":"system","content":CARD_ONLY_SYSTEM}]
    if block and card_placement=="system":
        expected.append({"role":"system","content":block})
    expected.append({"role":"user","content":case["question"]+("\n\n"+block if block and card_placement=="question_suffix" else "")})
    messages=[row for row in request.get("messages",[]) if row.get("content")!=""]
    issues=[]
    if card_placement not in {"system","question_suffix"}:
        issues.append("unknown_card_placement")
    if messages!=expected:
        issues.append("request_differs_from_question_and_recorded_cards")
    if request.get("tools"):
        issues.append("unexpected_tools")
    for card in cards:
        if hashlib.sha256(card["rendered_content"].encode()).hexdigest()!=card["rendered_sha256"]:
            issues.append("card_render_hash_mismatch")
    if len(cards)!=result.get("actual_k"):
        issues.append("actual_k_mismatch")
    options=request.get("options",{})
    if options.get("temperature")!=0 or options.get("max_tokens")!=1200:
        issues.append("generation_parameters_differ")
    return issues


def verification_report(output):
    output=Path(output)
    definition=json.loads((output/"dataset.json").read_text(encoding="utf-8"))
    cases={case["case_id"]:case for case in definition["cases"]}
    with sqlite3.connect((output/"results.db").resolve().as_uri()+"?mode=ro",uri=True) as db:
        db.row_factory=sqlite3.Row
        tasks=[dict(row) for row in db.execute("SELECT * FROM daily_tasks WHERE suite='basic'")]
        calls=[dict(row) for row in db.execute("SELECT * FROM daily_calls WHERE phase='answer'")]
    by_task=defaultdict(list)
    for call in calls:
        by_task[call["task_id"]].append(call)
    issues=[]
    placements=set()
    for call in calls:
        request=json.loads(call["request_json"])
        for message in request.get("messages",[]):
            if "<retrieved-cards>" in (message.get("content") or ""):
                placements.add("system" if message["role"]=="system" else "question_suffix")
    placement=next(iter(placements)) if len(placements)==1 else "system"
    if len(placements)>1:
        issues.append({"reason":"inconsistent_card_placement","placements":sorted(placements)})
    source_projects=Counter()
    branch_paths=[]
    exposure_count=0
    for task in tasks:
        result=json.loads(task["result_json"])
        case=cases[task["case_id"]]
        requests=by_task[task["task_id"]]
        if len(requests)!=1 and not task["reused_from"]:
            issues.append({"task_id":task["task_id"],"reason":"answer_call_count","actual":len(requests)})
        elif requests:
            issues.extend({"task_id":task["task_id"],"reason":reason} for reason in
                          verify_answer_request(case,result,json.loads(requests[0]["request_json"]),card_placement=placement))
        project=case.get("world",{}).get("project","")
        source_projects["selected"]+=len(result.get("cards",[]))
        source_projects["exact_project_mentioned"]+=sum(project in card["rendered_content"] for card in result.get("cards",[]))
        path=Path(result["runtime_path"]).resolve()
        branch_paths.append(str(path))
        with sqlite3.connect(path.as_uri()+"?mode=ro",uri=True) as db:
            modern=bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='memory_jobs'").fetchone())
            if modern:
                exposures=db.execute("SELECT json_extract(input_json,'$.card_id'),json_extract(input_json,'$.card_revision') FROM memory_jobs WHERE job_type='reflection' AND json_extract(input_json,'$.turn_id')=?",(result["turn_id"],)).fetchall()
                judged=db.execute("SELECT count(*) FROM memory_jobs WHERE job_type='reflection' AND status='completed'").fetchone()[0]
                extraction=db.execute("SELECT count(*) FROM memory_jobs WHERE job_type='extract' AND input_json LIKE ?",('%'+result["turn_id"]+'%',)).fetchone()[0]
            else:
                # 已发布的旧测评库只读原表，不通过现行卡片模型解释归档。
                exposures=db.execute("SELECT card_id,card_revision FROM memory_card_decisions WHERE decision_type='usage' AND turn_id=?",(result["turn_id"],)).fetchall()
                judged=db.execute("SELECT COUNT(*) FROM memory_card_decisions WHERE decision_type='usage' AND judged_at IS NOT NULL").fetchone()[0]
                extraction=db.execute("SELECT COUNT(*) FROM jobs WHERE job_type='memory.extract' AND input_json LIKE ?",('%'+result["turn_id"]+'%',)).fetchone()[0]
            expected={(card["card_id"],card["card_revision"]) for card in result["cards"] if card["kind"]=="reusable_experience"}
            if set(exposures)!=expected or len(exposures)!=len(expected):
                issues.append({"task_id":task["task_id"],"reason":"experience_exposure_mismatch"})
            exposure_count+=len(exposures)
            if judged:
                issues.append({"task_id":task["task_id"],"reason":"unexpected_basic_feedback"})
            if extraction:
                issues.append({"task_id":task["task_id"],"reason":"answer_reextraction"})
    result={"basic_tasks":len(tasks),"real_answer_calls":len(calls),"unique_runtime_branches":len(set(branch_paths)),
            "experience_exposures":exposure_count,"issues":issues,"passed":not issues,
            "project_reference_diagnostic":dict(source_projects),
            "diagnostic_note":"项目名引用是可核验的相关性代理，不等于语义相关度；跨项目通用经验仍可能适用。",
            "scope":"只证明请求完整、无额外历史、无工具及分支反馈隔离，不证明生成内容语义正确"}
    save_json(output/"integrity-audit.json",result)
    return result
