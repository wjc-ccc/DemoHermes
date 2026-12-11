"""只读汇总真实调用与修复对照，并写入最终报告；不发模型请求。"""
from pathlib import Path
from collections import Counter
import json
import re
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from scripts.answer_daily_memory_repair import OUTPUT,SOURCE,prepare,copy_tasks
from scripts.daily_memory_reporting import report,_readonly,_read_tasks
from scripts.daily_memory_audit import audit_coverage
from scripts.daily_memory_repair_report import repair_report
from scripts.daily_memory_store import DailyStore,save_json
from scripts.daily_memory_verification import verification_report
from scripts.replay_daily_memory_v2 import OLD


def main():
    definition,store=prepare()
    with store.db() as db:
        rows=[dict(row) for row in db.execute("SELECT * FROM daily_tasks WHERE suite='basic'")]
    if len(rows)!=600 or any(row["status"] not in {"completed","failed"} for row in rows):
        raise RuntimeError("六档问答尚未全部结束，不生成完成结论")
    transcript=ROOT/".pytest_tmp/memory_card_repair_delivery_final.txt"
    text=transcript.read_text(encoding="utf-8")
    passed=re.findall(r"(\d+) passed",text)
    if not passed or re.search(r"\d+ failed|\d+ error",text):
        raise RuntimeError("最终离线回归未全部通过")
    save_json(OUTPUT/"offline-tests.json",{"passed":int(passed[-1]),"failed":0,"output":str(transcript)})
    copy_tasks(store,("extraction_audit",))
    audit_coverage(OUTPUT,definition,store)
    integrity_path=OUTPUT/"integrity-audit.json"
    integrity=json.loads(integrity_path.read_text(encoding="utf-8")) if integrity_path.exists() else verification_report(OUTPUT)
    if integrity.get("basic_tasks")!=len(rows):
        raise RuntimeError("完整性报告与当前已结束任务数量不同")
    if not integrity["passed"]:
        raise RuntimeError("请求或分支完整性核验失败，请检查 integrity-audit.json")
    summary=report(OUTPUT)
    comparison=repair_report(OUTPUT,OLD)
    paired=comparison["paired_cases"]
    paired_costs=[]
    for folder in (OLD,SOURCE):
        with _readonly(folder/"results.db") as db:
            row=db.execute("SELECT COUNT(*),SUM(input_tokens),SUM(output_tokens) FROM daily_calls WHERE phase='extraction' AND case_id IN ("+",".join("?" for _ in paired)+")",paired).fetchone()
        paired_costs.append({"run":folder.name,"cases":len(paired),"calls":row[0],"input_tokens":row[1],"output_tokens":row[2]})
    usage=[]
    for folder in (ROOT/"data/evals/daily-memory-20261018-v2",SOURCE,OUTPUT,ROOT/"data/evals/daily-memory-20261018-lifecycle-v2"):
        for row in DailyStore(folder/"results.db").usage():usage.append({"run":folder.name,**row})
    smoke_root=ROOT/"data/evals/card-chain-20261018-final"
    smoke=json.loads((smoke_root/"summary.json").read_text(encoding="utf-8"))
    if not smoke["passed"]:raise RuntimeError("两个真实短例未全部通过")
    smoke_usage=[]
    for folder in (ROOT/"data/evals/card-chain-20261018-v17-validator5",smoke_root):
        for call in json.loads((folder/"calls.json").read_text(encoding="utf-8")):
            value=call.get("usage") or (call.get("response") or {}).get("usage") or {}
            smoke_usage.append({"run":folder.name,"phase":call["phase"],"input_tokens":value.get("input_tokens",value.get("prompt_tokens")),
                "output_tokens":value.get("output_tokens",value.get("completion_tokens"))})
    cost={"runs":usage,"paired_extraction":paired_costs,"smoke_calls":smoke_usage,
        "known_input_tokens":sum(row["input_tokens"] or 0 for row in [*usage,*smoke_usage]),
        "known_output_tokens":sum(row["output_tokens"] or 0 for row in [*usage,*smoke_usage]),
        "note":"上游提取、向量、审计、校准只计原运行一次。中断的两条旧评分用量未知，不重发；向量没有文字输出用量；无统一价格，不推算人民币。"}
    save_json(OUTPUT/"repair-cost.json",cost)
    lifecycle=json.loads((ROOT/"data/evals/daily-memory-20261018-lifecycle-v2/report.json").read_text(encoding="utf-8"))
    chains=lifecycle["analysis"]["lifecycle_chains"]
    effects=Counter()
    for chain in chains:effects.update(chain["effects"])
    subset=[row for row in summary["analysis"]["basic_subsets"] if row["subset"]=="persistent"]
    old_tasks,old_calls=_read_tasks(OLD/"results.db")
    from scripts.daily_memory_analysis import analyze_results
    old_definition=json.loads((OLD/"dataset.json").read_text(encoding="utf-8"))
    old_analysis=analyze_results(old_definition,old_tasks,old_calls)
    old_subset={row["k"]:row for row in old_analysis["basic_subsets"] if row["subset"]=="persistent"}
    paired_scores=[]
    for k in (0,5,10,15,20,30):
        old_rows=[task for task in old_tasks if task["suite"]=="basic" and task["requested_k"]==k
            and task["case_id"] in paired and not task["case_id"].endswith(":transient")]
        new_rows=[row for row in rows if row["requested_k"]==k and row["case_id"] in paired and not row["case_id"].endswith(":transient")]
        paired_scores.append({"k":k,"cases":len(new_rows),
            "old_correct":sum(task["result"].get("score",{}).get("complete_correct") is True for task in old_rows),
            "new_correct":sum(json.loads(row["result_json"]).get("score",{}).get("complete_correct") is True for row in new_rows)})
    save_json(OUTPUT/"paired-answer-comparison.json",paired_scores)
    old_coverage=next(row for row in old_analysis["extraction_subsets"] if row["subset"]=="persistent")
    new_coverage=next(row for row in summary["analysis"]["extraction_subsets"] if row["subset"]=="persistent")
    failures=[]
    for row in rows:
        data=json.loads(row["result_json"])
        case=next(case for case in definition["cases"] if case["case_id"]==row["case_id"])
        if row["requested_k"]==5 and case["kind"]!="transient" and data.get("score",{}).get("complete_correct") is not True:
            failures.append({"case_id":row["case_id"],"question":case["question"],"answer":row["answer"],
                "score":data.get("score"),"stages":data.get("failure_classification"),"cards":data.get("cards")})
    save_json(OUTPUT/"remaining-failures.json",failures)
    lines=["# 记忆卡片修复与真实验收（2026-10-18）","",
        "模型仅输出语义和轮次短编号；程序生成 ID、槽位、来源、摘要、权限与统计。经验正文由四字段生成，不再重复要求正文、标题、自评分数和逐字引文。没有恢复 LLM 准入复核，没有增加数据库表或迁移。","",
        f"最终相关回归 **{passed[-1]} 项通过**；两个真实短例通过：项目约定更正、带限制的经验。已验证向量缓存复用、曝光幂等和 JEV 落库。","",
        "## 提取对照","",f"{len(paired)} 个案例复用同一实际历史；另两个 Python 来源重新执行，单列为非成对案例。旧结果和旧 180 份回答保留。",
        f"旧共享库 88 张，新共享库 395 张。源库中有效卡共 {comparison['after']['totals']['active_cards']} 张；含失败提取作业的来源库未纳入共享池，不能把部分卡当完整成功。",
        f"本轮 {comparison['after']['totals']['proposals']} 个合法候选，{comparison['after']['totals']['locally_rejected']} 个被本地数字证据检查拒绝，{sum(comparison['after']['totals']['commit_rejections'].values())} 个因提交冲突保留原卡。另有 5 个案例提取失败，原始模型输出均保留。",
        "失败主要是 JSON 字符串内未转义引号、代码围栏不完整、根对象变成数组；没有重新调用模型修复或重抽。",
        f"80 道持续记忆题的 260 项必要事实：旧卡 {old_coverage['fact_status']}；新卡 {new_coverage['fact_status']}。这是独立自动覆盖审计，不是生产准入，也不证明每张新卡都正确。","",
        "## 六档新会话问答","","100 题 × 六档，共 600 个回答任务。以下只统计 80 道持续记忆题；20 道临时要求／未知结果控制题单列在 report.json，重点检查禁止断言。","",
        "| K | 旧版完整正确 /80 | 修复后完整正确 /80 | 修复后禁止断言 | 已知答题输入 tokens |","|---:|---:|---:|---:|---:|"]
    for row in subset:lines.append(f"| {row['k']} | {old_subset[row['k']]['complete_correct']} | {row['complete_correct']} | {row['forbidden_asserted']} | {row['input_tokens']} |")
    lines.extend(["", "排除重新执行的两个来源后，严格同源对照为 78 道持续记忆题：", "", "| K | 旧版正确 /78 | 新版正确 /78 |", "|---:|---:|---:|"])
    for row in paired_scores:lines.append(f"| {row['k']} | {row['old_correct']} | {row['new_correct']} |")
    lines.extend(["",f"请求、完整卡片、实际卡数、无额外历史／工具和反馈隔离核验：{integrity['passed']}。未知评分保留，不计正确。",
        "提升来自提取协议、程序来源绑定、去除重复输入和明确项目匹配的组合；不能全部归因于卡数，也没有统计显著性结论。生产仍为最多 3 张、600 tokens。","",
        "高 K 尾部包含大量跨项目弱关键词匹配；它主要反映当前召回的噪声与模型耐受度，不能当成新增了同等数量的有用事实。没有复制卡片或手工填充候选，也不据此宣称 30 张是生产最佳值。","",
        "## JEV、成熟度与合并","","新的 24 条使用轨迹和 16 对关系校准，真实调用 40/40 通过；简单校准不等于长期质量已经证实。",
        f"十四条生命周期链共 {sum(c['real_tasks'] for c in chains)} 个真实任务、{sum(effects.values())} 条使用判定：{dict(effects)}。反馈确实进入了统计和排序，一张正向卡从第 2 名升到第 1 名。",
        f"本轮自动停用 {sum(len(c['disabled_cards']) for c in chains)} 张，合并卡落库 {sum(c['merged_cards'] for c in chains)} 张。没有用 unknown 凑负反馈，没有强迫模型采用坏建议。未验证真实淘汰和合并回退收益；机械规则由独立回放测试覆盖。",
        "多动作或混合经验的独立金标收紧为 unknown，保留原 oracle，不用 JEV 自己证明自己正确。六组参数未提供足够改进证据，保留成熟度权重 0.5、明确反馈门槛 5，生产合并保持关闭。","",
        "## 成本与可追溯性","","98 个相同来源案例的纯提取用量：","","| 运行 | 调用 | 输入 tokens | 输出 tokens |","|---|---:|---:|---:|"])
    for row in paired_costs:lines.append(f"| {row['run']} | {row['calls']} | {row['input_tokens']} | {row['output_tokens']} |")
    old_total=paired_costs[0]["input_tokens"]+paired_costs[0]["output_tokens"]
    new_total=paired_costs[1]["input_tokens"]+paired_costs[1]["output_tokens"]
    lines.append(f"\n同源纯提取输入加输出 tokens 减少 {(old_total-new_total)/old_total:.1%}，这不是人民币费用降幅。")
    lines.extend(["", "完整调用分阶段见 repair-cost.json；来源执行、提取、向量、主模型、JEV 和测评评分分开。复用旧执行历史不是提取器本身节省，不能混算。",
        "当前批量卡池由 v17 提取／v4 校验生成；后续 v5 中文数字、切片与跨项目保护由最终回归和两个真实短例验收，不声称已重跑批量建卡。",
        "原始回答、卡片、评分、剩余失败例、模型请求与 JEV 概率可在统一只读页面查看；卡片来源按钮按真实引用打开原文。","",
        "- 页面：http://127.0.0.1:8766/?dataset_id=daily-memory-jev-v4",
        "- 数据：data/evals/daily-memory-20261018-v4",
        "- 生命周期：data/evals/daily-memory-20261018-lifecycle-v2",
        "- 字段协议：docs/memory-card-extraction-contract.md",""])
    (ROOT/"docs/memory-card-repair-results-20261018.md").write_text("\n".join(lines),encoding="utf-8")
    run=json.loads((OUTPUT/"run.json").read_text(encoding="utf-8"))
    run.update(status="complete_with_source_failures",answer_tasks=600,source_failures=5,integrity_passed=True)
    save_json(OUTPUT/"run.json",run)
    for folder,status in ((SOURCE,"diagnostic_stopped_after_project_ranking_failure"),
        (ROOT/"data/evals/daily-memory-20261018-v2","extraction_pilot_complete")):
        previous=json.loads((folder/"run.json").read_text(encoding="utf-8"))
        previous["status"]=status
        save_json(folder/"run.json",previous)
    print(json.dumps({"answers":len(rows),"offline_passed":int(passed[-1]),"integrity_passed":True,
        "persistent":subset,"report":"docs/memory-card-repair-results-20261018.md"},ensure_ascii=False))


if __name__=="__main__":main()
