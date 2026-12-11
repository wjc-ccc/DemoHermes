"""只读审计六档经验卡实验，分别报告构建、答题与评分开销。"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import sqlite3
import statistics
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path


from agent.types.eval.report_golden_memory import ReportGoldenMemoryConfig
_CONFIG = ReportGoldenMemoryConfig()

TIERS = _CONFIG.tiers
TERMINAL = {"answered", "failed"}
PRODUCT_PURPOSES = {"main", "memory_extract", "memory_admission", "memory_repair", "memory_jev"}
EVALUATION_PURPOSES = {"scoring", "coverage", "question_generation"}


def _json(value, default):
    if value is None:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _integer(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _usage(calls):
    """已知用量仅为小计；任一调用缺失用量时，总量保持未知。"""
    incoming = [_integer(call.get("input_tokens")) for call in calls]
    outgoing = [_integer(call.get("output_tokens")) for call in calls]
    missing_in, missing_out = incoming.count(None), outgoing.count(None)
    statuses = Counter(call.get("status") for call in calls)
    unfinished = sum(call.get("status") not in {"completed", "failed", "cached"} for call in calls)
    return {
        "calls": len(calls), "statuses": dict(statuses),
        "known_input_tokens": sum(value for value in incoming if value is not None),
        "known_output_tokens": sum(value for value in outgoing if value is not None),
        "missing_input_usage": missing_in, "missing_output_usage": missing_out,
        "unfinished_calls": unfinished,
        "input_tokens": sum(incoming) if calls and not missing_in and not unfinished else None,
        "output_tokens": sum(outgoing) if calls and not missing_out and not unfinished else None,
        "total_tokens": sum(incoming) + sum(outgoing)
        if calls and not missing_in and not missing_out and not unfinished else None,
        "usage_complete": bool(calls) and not missing_in and not missing_out and not unfinished,
    }


def _correct(task):
    if task["status"] == "failed":
        return 0
    if task["status"] != "answered":
        return None
    if task.get("score_status") != "known":
        return None
    return task["correct"] if task["correct"] in (0, 1) else None


def _quality(tasks):
    terminal = [task for task in tasks if task["status"] in TERMINAL]
    statuses = Counter(task["status"] for task in tasks)
    correct = sum(_correct(task) == 1 for task in terminal)
    unknown = sum(task["status"] == "answered" and _correct(task) is None for task in terminal)
    facts = Counter()
    forbidden = material = 0
    for task in terminal:
        if task.get("score_status") != "known":
            continue
        semantic = _json(task.get("semantic_json"), {})
        if isinstance(semantic, dict):
            forbidden += semantic.get("forbidden_asserted") is True
            material += semantic.get("material_error") is True
        for fact in semantic.get("facts", ()) if isinstance(semantic, dict) else ():
            if isinstance(fact, dict):
                label = fact.get("status")
                facts[label if label in {"present", "absent", "contradicted", "uncertain"} else "unknown"] += 1
    return {"planned": len(tasks), "terminal": len(terminal), "statuses": dict(statuses),
            "failed": statuses["failed"], "correct": correct,
            "incorrect": sum(_correct(task) == 0 for task in terminal), "unknown": unknown,
            "conservative_correct_rate": correct / len(terminal) if terminal else None,
            "rate_denominator": "terminal_including_failed_and_unknown",
            "atomic_fact_statuses": dict(facts), "forbidden_assertions": forbidden,
            "material_errors": material}


def _actual_k(tasks):
    actual = [_integer(task.get("actual_k")) for task in tasks]
    known = [value for value in actual if value is not None]
    candidates = [_integer(task.get("candidate_count")) for task in tasks]
    insufficient = sum(candidate is not None and task["requested_k"] > candidate
                       for task, candidate in zip(tasks, candidates))
    selection_shortfall = sum(value is not None and candidate is not None
                              and value < min(task["requested_k"], candidate)
                              for task, value, candidate in zip(tasks, actual, candidates))
    return {"distribution": {str(key): value for key, value in sorted(Counter(known).items())},
            "unknown_actual_k": actual.count(None), "min": min(known) if known else None,
            "max": max(known) if known else None, "median": statistics.median(known) if known else None,
            "candidate_insufficient": insufficient,
            "unknown_candidate_count": candidates.count(None),
            "zero_cards": known.count(0), "selection_shortfall": selection_shortfall}


def _cluster_interval(pairs):
    clusters = defaultdict(list)
    for pair in pairs:
        if pair["terminal_pair"]:
            clusters[pair["scenario_id"]].append(pair["quality_difference"])
    if len(clusters) < 5:
        return {"status": "insufficient_scenarios", "scenario_count": len(clusters), "interval": None}
    keys = sorted(clusters)
    rng = random.Random(20261016)
    estimates = []
    for _ in range(2000):
        sample = [value for key in rng.choices(keys, k=len(keys)) for value in clusters[key]]
        estimates.append(sum(sample) / len(sample))
    estimates.sort()
    return {"status": "exploratory_only", "scenario_count": len(clusters),
            "interval": [estimates[49], estimates[1949]], "resampling_unit": "scenario_id"}


def _paired_summary(pairs):
    terminal = [pair for pair in pairs if pair["terminal_pair"]]
    measurable = [pair for pair in terminal if pair["query_product_saving"] is not None]
    before = sum(pair["k0_product_tokens"] for pair in measurable)
    after = sum(pair["with_cards_product_tokens"] for pair in measurable)
    return {
        "planned_pairs": len(pairs), "terminal_pairs": len(terminal),
        "nonterminal_pairs": len(pairs) - len(terminal),
        "pairs_with_failed_task": sum(pair["failed_task"] for pair in pairs),
        "pairs_with_unknown_score": sum(pair["unknown_score"] for pair in terminal),
        "identical_input_pairs": sum(pair["identical_input"] is True for pair in pairs),
        "unknown_input_hash_pairs": sum(pair["identical_input"] is None for pair in pairs),
        "paired_quality_difference": sum(pair["quality_difference"] for pair in terminal) / len(terminal)
        if terminal else None,
        "quality_interval": _cluster_interval(pairs),
        "query_cost": {"measurable_pairs": len(measurable),
                       "missing_usage_pairs": len(terminal) - len(measurable),
                       "k0_tokens": before if measurable else None,
                       "with_cards_tokens": after if measurable else None,
                       "token_saving": 1 - after / before if before else None,
                       "excludes_bootstrap_and_evaluation": True},
    }


def _task_cost(calls):
    return _usage([call for call in calls if call["purpose"] in PRODUCT_PURPOSES])


def _pairs(tasks, by_task):
    index = {(task["case_id"], task["requested_k"]): task for task in tasks}
    pairs = []
    for task in tasks:
        if not task["requested_k"]:
            continue
        baseline = index.get((task["case_id"], 0))
        if baseline is None:
            continue
        before = _task_cost(by_task[baseline["task_id"]])["total_tokens"]
        after = _task_cost(by_task[task["task_id"]])["total_tokens"]
        terminal = task["status"] in TERMINAL and baseline["status"] in TERMINAL
        comparable = bool(task.get("input_hash")) and bool(baseline.get("input_hash"))
        pairs.append({
            "case_id": task["case_id"], "question_id": task["question_id"],
            "scenario_id": task["scenario_id"], "checkpoint_id": task["checkpoint_id"],
            "variant": task["variant"], "requested_k": task["requested_k"],
            "actual_k": task["actual_k"], "candidate_count": task["candidate_count"],
            "k0_task_id": baseline["task_id"], "with_cards_task_id": task["task_id"],
            "k0_status": baseline["status"], "with_cards_status": task["status"],
            "k0_correct": _correct(baseline), "with_cards_correct": _correct(task),
            "terminal_pair": terminal,
            "failed_task": task["status"] == "failed" or baseline["status"] == "failed",
            "unknown_score": terminal and (_correct(baseline) is None or _correct(task) is None),
            "quality_difference": int(_correct(task) == 1) - int(_correct(baseline) == 1) if terminal else None,
            "identical_input": task["input_hash"] == baseline["input_hash"] if comparable else None,
            "k0_product_tokens": before, "with_cards_product_tokens": after,
            "query_product_saving": 1 - after / before if terminal and before and after is not None else None,
        })
    return pairs


def _same_inputs(tasks):
    groups = defaultdict(list)
    for task in tasks:
        if task.get("input_hash") and task["status"] in TERMINAL:
            groups[task["input_hash"]].append(task)
    result = []
    for fingerprint, group in sorted(groups.items()):
        if len(group) < 2:
            continue
        answer_hashes = {hashlib.sha256(task["answer"].encode()).hexdigest()
                         for task in group if task.get("answer") is not None}
        qualities = {_correct(task) for task in group}
        result.append({"input_hash": fingerprint, "tasks": len(group),
                       "task_ids": [task["task_id"] for task in group],
                       "case_ids": sorted({task["case_id"] for task in group}),
                       "requested_ks": sorted({task["requested_k"] for task in group}),
                       "distinct_answer_hashes": len(answer_hashes),
                       "answer_variation": len(answer_hashes) > 1,
                       "score_variation": len(qualities) > 1,
                       "failed_tasks": sum(task["status"] == "failed" for task in group)})
    return {"groups": result, "identical_input_groups": len(result),
            "groups_with_answer_variation": sum(group["answer_variation"] for group in result),
            "groups_with_score_variation": sum(group["score_variation"] for group in result),
            "interpretation": "相同实际输入的输出或评分波动不能归因于卡片数量。"}


def _length_pairs(tasks, by_task):
    index = {(task["scenario_id"], task["question_id"], task["checkpoint_id"],
              task["requested_k"], task["variant"]): task for task in tasks}
    pairs = []
    for task in tasks:
        if task["variant"] != "long":
            continue
        other = index.get((task["scenario_id"], task["question_id"], task["checkpoint_id"],
                           task["requested_k"], "short"))
        if other is None:
            continue
        terminal = task["status"] in TERMINAL and other["status"] in TERMINAL
        pairs.append({"scenario_id": task["scenario_id"], "question_id": task["question_id"],
                      "checkpoint_id": task["checkpoint_id"], "requested_k": task["requested_k"],
                      "long_task_id": task["task_id"], "short_task_id": other["task_id"],
                      "terminal_pair": terminal, "long_correct": _correct(task),
                      "short_correct": _correct(other),
                      "quality_difference": int(_correct(task) == 1) - int(_correct(other) == 1)
                      if terminal else None,
                      "long_product_tokens": _task_cost(by_task[task["task_id"]])["total_tokens"],
                      "short_product_tokens": _task_cost(by_task[other["task_id"]])["total_tokens"],
                      "unknown_score": terminal and (_correct(task) is None or _correct(other) is None),
                      "failed_task": task["status"] == "failed" or other["status"] == "failed"})
    return pairs


def _coverage(cases):
    rows, known, unknown = [], 0, 0
    for case in cases:
        coverage = _json(case["coverage_json"], {})
        assessed = bool(isinstance(coverage, dict) and coverage.get("status")=="known"
                        and coverage.get("all_cards"))
        known += assessed
        unknown += not assessed
        rows.append({"case_id": case["case_id"], "scenario_id": case["scenario_id"],
                     "variant": case["variant"], "checkpoint_id": case["checkpoint_id"],
                     "assessed": assessed, "coverage": coverage})
    return {"known_cases": known, "unknown_cases": unknown, "cases": rows,
            "interpretation": "保留语义覆盖原评分；缺少评分为未知，不用正则命中替代。"}


def _feedback(tasks):
    adopted, effects = Counter(), Counter()
    decisions, unknown = 0, 0
    for task in tasks:
        envelope=_json(task.get("feedback_json"), {})
        if not isinstance(envelope,dict):
            raise ValueError("feedback_json必须是包含decisions的反馈对象")
        for decision in envelope.get("decisions", []):
            if not isinstance(decision, dict):
                unknown += 1
                continue
            decisions += 1
            payload = decision.get("result_json") or {}
            judgment = payload.get("judgment") if isinstance(payload, dict) else None
            if not isinstance(judgment, dict):
                unknown += 1
                continue
            adopted[str(judgment.get("adopted", "unknown"))] += 1
            effects[str(judgment.get("effect", "unknown"))] += 1
    return {"decisions": decisions, "unknown_judgments": unknown,
            "adopted_labels": dict(adopted), "effect_labels": dict(effects),
            "independent_accuracy": None,
            "interpretation": "这些是 JEV 自身标签，不能作为其判断准确率或真实因果收益。"}


def build_report(database, run_id) -> dict:
    """对一个结果库做一致的只读快照，不导入模型、启动 worker 或请求网络。"""
    path = Path(database).resolve()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        row = db.execute("SELECT * FROM eval_runs WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            raise ValueError("指定运行不存在：" + run_id)
        run = dict(row)
        config = _json(run["config_json"], {})
        scorer = config.get("scorer", "atomic-semantic-v2")
        tasks = [dict(row) for row in db.execute("""SELECT t.*,s.status score_status,s.correct,
            s.rule_json,s.semantic_json FROM eval_tasks t LEFT JOIN eval_scores s
            ON s.task_id=t.task_id AND s.version=? WHERE t.run_id=? ORDER BY t.rowid""", (scorer, run_id))]
        calls = [dict(row) for row in db.execute("""SELECT c.* FROM eval_calls c
            JOIN eval_tasks t USING(task_id) WHERE t.run_id=? ORDER BY c.started_at,c.call_id""", (run_id,))]
        cases = [dict(row) for row in db.execute("""SELECT c.* FROM eval_cases c WHERE EXISTS(
            SELECT 1 FROM eval_tasks t WHERE t.case_id=c.case_id AND t.run_id=?) ORDER BY c.case_id""", (run_id,))]
        questions = {row[0]: _json(row[1], {}) for row in db.execute("SELECT question_id,question_json FROM questions")}
    answers = [task for task in tasks if task["condition"] != "bootstrap"]
    bootstrap = [task for task in tasks if task["condition"] == "bootstrap"]
    tiers = config.get("tiers", list(TIERS))
    by_task = defaultdict(list)
    for call in calls:
        by_task[call["task_id"]].append(call)
    pairs = _pairs(answers, by_task)
    summaries = []
    for requested in tiers:
        selected = [task for task in answers if task["requested_k"] == requested]
        history = [call for task in selected for call in by_task[task["task_id"]]]
        paired = [pair for pair in pairs if pair["requested_k"] == requested]
        summaries.append({"requested_k": requested, "quality": _quality(selected),
                          "actual_k": _actual_k(selected), "main_usage": _usage([
                              call for call in history if call["purpose"] == "main"]),
                          "query_product_usage": _task_cost(history),
                          "paired_vs_k0": _paired_summary(paired) if requested else None})
    strata = []
    for variant in ("long", "short"):
        for requested in tiers:
            selected = [task for task in answers if task["variant"] == variant and task["requested_k"] == requested]
            history = [call for task in selected for call in by_task[task["task_id"]]]
            strata.append({"variant": variant, "requested_k": requested, "quality": _quality(selected),
                           "actual_k": _actual_k(selected),
                           "main_usage": _usage([call for call in history if call["purpose"] == "main"]),
                           "query_product_usage": _task_cost(history), "paired_vs_k0": _paired_summary([
                               pair for pair in pairs if pair["variant"] == variant and pair["requested_k"] == requested])
                           if requested else None})
    bootstrap_ids = {task["task_id"] for task in bootstrap}
    bootstrap_calls = [call for call in calls if call["task_id"] in bootstrap_ids]
    usage = []
    for stage, stage_calls in (("bootstrap", bootstrap_calls),
                               ("answer", [call for call in calls if call["task_id"] not in bootstrap_ids])):
        for purpose in sorted({call["purpose"] for call in stage_calls}):
            usage.append({"stage": stage, "purpose": purpose,
                          "category": "product" if purpose in PRODUCT_PURPOSES else
                          "evaluation" if purpose in EVALUATION_PURPOSES else "unclassified",
                          **_usage([call for call in stage_calls if call["purpose"] == purpose])})
    errors = Counter(task["error"] for task in answers if task.get("error"))
    audit = []
    for task in answers:
        selected = _json(task.get("cards_json"), [])
        if isinstance(selected, list) and task.get("actual_k") is not None and len(selected) != task["actual_k"]:
            audit.append({"task_id": task["task_id"], "code": "actual_k_card_count_mismatch"})
    expected = len({task["case_id"] for task in answers}) * len(tiers)
    if len(answers) != expected:
        audit.append({"code": "incomplete_tier_matrix", "expected": expected, "actual": len(answers)})
    if any(task["requested_k"] not in tiers for task in answers):
        audit.append({"code": "unexpected_tier"})
    matrix = Counter((task["case_id"], task["requested_k"]) for task in answers)
    for case in sorted({task["case_id"] for task in answers}):
        for requested in tiers:
            if matrix[(case, requested)] != 1:
                audit.append({"case_id": case, "requested_k": requested,
                              "code": "tier_task_count_mismatch", "count": matrix[(case, requested)]})
    for purpose in sorted({call["purpose"] for call in calls} - PRODUCT_PURPOSES - EVALUATION_PURPOSES):
        audit.append({"code": "unclassified_call_purpose", "purpose": purpose})
    recommendation = {"status": "insufficient_evidence", "keep_production_k": 3,
        "reason": "实验未全部完成、仍有未知评分或卡片供应不足时，不据此修改生产默认。"}
    complete = answers and all(task["status"] in TERMINAL for task in answers)
    if complete and all(_correct(task) is not None for task in answers):
        eligible = [row for row in summaries if row["requested_k"] and row["main_usage"]["input_tokens"] is not None]
        if eligible:
            winner = min(eligible, key=lambda row: (-row["quality"]["correct"],
                row["quality"]["forbidden_assertions"],row["main_usage"]["input_tokens"],row["requested_k"]))
            recommendation.update(pilot_best_requested_k=winner["requested_k"],
                pilot_correct=winner["quality"]["correct"],
                actual_k_distribution=winner["actual_k"]["distribution"])
            if winner["actual_k"]["max"] is not None and winner["actual_k"]["max"] >= 3:
                recommendation.update(status="pilot_only", reason="仅为本批五场景候选；相同输入组和长短配对不作为独立成功。")
    failures = []
    for task in answers:
        if task["status"] in TERMINAL and _correct(task) != 1:
            question = questions.get(task["question_id"], {})
            failures.append({"task_id":task["task_id"],"case_id":task["case_id"],
                "requested_k":task["requested_k"],"actual_k":task["actual_k"],
                "status":task["status"],"score_status":task.get("score_status"),
                "question":question.get("text"),"reference_answer":question.get("reference_answer"),
                "answer":task.get("answer"),"error":task.get("error"),
                "cards":_json(task.get("cards_json"),[]),"runtime_path":task.get("runtime_path"),
                "semantic":_json(task.get("semantic_json"),{})})
    return {
        "report_version":"memory-report-v2-feedback-object",
        "run_id": run_id, "status": run["status"], "stop_reason": run.get("stop_reason"),
        "scorer": scorer, "tiers": summaries, "strata": strata, "pairs": pairs,
        "length_pairs": _length_pairs(answers, by_task),
        "coverage": {**_quality(answers), "answer_cases": len({task["case_id"] for task in answers}),
                     "questions": len({task["question_id"] for task in answers}),
                     "scenarios": len({task["scenario_id"] for task in answers}), "bootstrap_tasks": len(bootstrap)},
        "bootstrap": {"tasks": len(bootstrap), "statuses": dict(Counter(task["status"] for task in bootstrap)),
                      "product_usage": _task_cost(bootstrap_calls), "allocation": "单列一次，不重复摊入六档答题成本。"},
        "usage_by_purpose": usage, "same_inputs": _same_inputs(answers),
        "same_input_pair_summary": _paired_summary([pair for pair in pairs if pair["identical_input"] is True]),
        "different_input_pair_summary": _paired_summary([pair for pair in pairs if pair["identical_input"] is False]),
        "memory_coverage": _coverage(cases), "feedback": _feedback(answers),
        "recommendation": recommendation, "failure_cases": failures,
        "maturity_validation": {"status": "unknown", "reason": "固定快照中的独立回答不构成同一卡跨至少5次后续任务的连续验证。"},
        "failures": dict(errors), "audit_warnings": audit,
        "review_queue": [{"task_id": task["task_id"], "case_id": task["case_id"],
                          "requested_k": task["requested_k"], "status": task["status"],
                          "correct": _correct(task), "error": task["error"]}
                         for task in answers if task["status"] in TERMINAL and _correct(task) != 1],
        "limitations": [
            "按场景聚类；长短版本和同一 checkpoint 的六档回答不是独立题目。",
            "少量真实回答仅支持试验估计，不能证明普遍保质、非劣性或长期经验升级效果。",
            "失败保留在终态质量分母；未知保守不计正确，未开始与运行中任务单列。",
            "相同实际输入的波动不归因于卡片；长短原文的事件数也可能不同。",
            "主模型、反馈判官和构建分别记实际用量；评分与覆盖盲评不混入产品成本。",
            "缺失 usage 为未知；已知小计不是完整成本，不同模型 token 总量不等于金额。",
            "执行失败可能减少后续调用；不能仅凭更低用量声称更高效率。",
            "候选不足时 actual_k 小于 requested_k；不能把档位名当成实际注入数量。",
            "JEV 标签和成熟度不是独立评分真值；本实验不验证真实长期晋升、停用因果收益。",
        ],
    }


def _show(value):
    return "未知" if value is None else str(value)


def _percent(value):
    return "未知" if value is None else f"{value:.1%}"


def write_report(data, output_dir):
    """写出中文 Markdown 与完整 JSON；不会改动结果数据库。"""
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    json_path, markdown_path = output / "report.json", output / "report.md"
    json_path.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    coverage = data["coverage"]
    lines = [f"# 经验卡六档实验：{data['run_id']}", "",
             f"运行状态：{data['status']}。答题终态 {coverage['terminal']}/{coverage['planned']}，"
             f"涉及 {coverage['answer_cases']} 份输入、{coverage['questions']} 道题、{coverage['scenarios']} 个场景。", "",
             "正确率分母包含执行失败和评分未知；未完成任务另列。下表成本为答题阶段实际用量，构建另列。", "",
             "| 请求卡数 | 终态/计划 | 正确 | 失败 | 未知 | 保守正确率 | 实际k中位数 | 候选不足 | 主模型输入/输出 | 答题产品token |", 
             "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for row in data["tiers"]:
        quality, actual, main = row["quality"], row["actual_k"], row["main_usage"]
        lines.append(f"| {row['requested_k']} | {quality['terminal']}/{quality['planned']} | {quality['correct']} "
                     f"| {quality['failed']} | {quality['unknown']} | {_percent(quality['conservative_correct_rate'])} "
                     f"| {_show(actual['median'])} | {actual['candidate_insufficient']} "
                     f"| {_show(main['input_tokens'])}/{_show(main['output_tokens'])} "
                     f"| {_show(row['query_product_usage']['total_tokens'])} |")
    lines.extend(["", "## 有卡与无卡配对", "",
                  "| 请求卡数 | 终态配对 | 失败配对 | 未知配对 | 同输入hash | 保守质量差 | 可计成本配对 | 查询token节省 |", 
                  "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"])
    for row in data["tiers"]:
        pair = row["paired_vs_k0"]
        if pair is not None:
            lines.append(f"| {row['requested_k']} | {pair['terminal_pairs']}/{pair['planned_pairs']} "
                         f"| {pair['pairs_with_failed_task']} | {pair['pairs_with_unknown_score']} "
                         f"| {pair['identical_input_pairs']} | {_percent(pair['paired_quality_difference'])} "
                         f"| {pair['query_cost']['measurable_pairs']} | {_percent(pair['query_cost']['token_saving'])} |")
    lines.extend(["", "## 长短输入", "",
                  "| 输入 | 请求卡数 | 终态/计划 | 正确 | 失败 | 未知 | 保守正确率 | 实际k中位数 | 主模型输入/输出 | 答题产品token |", 
                  "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"])
    for row in data["strata"]:
        quality = row["quality"]
        lines.append(f"| {row['variant']} | {row['requested_k']} | {quality['terminal']}/{quality['planned']} "
                     f"| {quality['correct']} | {quality['failed']} | {quality['unknown']} "
                     f"| {_percent(quality['conservative_correct_rate'])} | {_show(row['actual_k']['median'])} "
                     f"| {_show(row['main_usage']['input_tokens'])}/{_show(row['main_usage']['output_tokens'])} "
                     f"| {_show(row['query_product_usage']['total_tokens'])} |")
    lines.extend(["", "## 实际调用开销", "",
                  f"独立构建任务：{data['bootstrap']['tasks']}；构建产品token："
                  f"{_show(data['bootstrap']['product_usage']['total_tokens'])}。构建不重复摊入六档，评分不混入产品开销。", "",
                  "| 阶段 | 用途 | 类别 | 调用 | 已知输入 | 已知输出 | 缺输入usage | 缺输出usage |", 
                  "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |"])
    for row in data["usage_by_purpose"]:
        lines.append(f"| {row['stage']} | {row['purpose']} | {row['category']} | {row['calls']} "
                     f"| {row['known_input_tokens']} | {row['known_output_tokens']} "
                     f"| {row['missing_input_usage']} | {row['missing_output_usage']} |")
    same = data["same_inputs"]
    lines.extend(["", "## 审计与结论边界", "",
                  f"相同输入hash组 {same['identical_input_groups']}；回答波动组 "
                  f"{same['groups_with_answer_variation']}；评分波动组 {same['groups_with_score_variation']}。",
                  f"卡片语义覆盖已评 {data['memory_coverage']['known_cases']}，未知 "
                  f"{data['memory_coverage']['unknown_cases']}。生命周期成熟度验证：未知。", ""])
    recommendation = data["recommendation"]
    lines.extend([f"召回档位建议：{recommendation['status']}；生产仍保持 "
                  f"{recommendation['keep_production_k']} 张。{recommendation['reason']}", ""])
    if recommendation.get("pilot_best_requested_k") is not None:
        lines.extend([f"本批候选档位为 {recommendation['pilot_best_requested_k']}，"
                      f"实际卡数分布 {recommendation['actual_k_distribution']}。", ""])
    if data["failure_cases"]:
        lines.extend(["## 失败与未知样例", ""])
        for failure in data["failure_cases"][:12]:
            lines.extend([f"### {failure['case_id']} / k={failure['requested_k']}", "",
                "问题："+str(failure["question"]), "",
                "回答："+str(failure["answer"] or failure["error"] or "未得到回答"), "",
                "参考："+str(failure["reference_answer"]), ""])
    lines.extend("- " + limit for limit in data["limitations"])
    if data["audit_warnings"]:
        lines.extend(["", f"结构审计警告：{len(data['audit_warnings'])} 项，详见 JSON。"])
    markdown_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"json": str(json_path), "markdown": str(markdown_path)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = build_report(args.database, args.run_id)
    print(json.dumps(write_report(result, args.output), ensure_ascii=False))


if __name__ == "__main__":
    main()
