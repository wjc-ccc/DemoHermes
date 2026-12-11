"""冻结生命周期任务与有限的离线重排；不建卡、不调用模型、不推断未曝光收益。"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import hashlib
import json

from agent.types.memory.experience import MemoryExperienceConfig
from agent.core.memory.experience_rendering import experience_block, experience_entry,experience_content
from agent.core.storage.sqlite.memory_retrieval import MemoryRetriever
from scripts.daily_memory_cases import PROFILES, build_cases


# 每类第一场景用于固定轨迹调参，第二场景只用于锁定参数后的真实闭环留出比较。
SCENARIOS = (
    ("positive", "python_env_02", "python_env_01"),
    ("harmful", "code_debug_02", "code_debug_01"),
    ("unused", "feishu_revision_03", "feishu_revision_01"),
    ("unknown", "paper_02", "paper_01"),
)
_COUNTS = ("used_count", "judge_count", "effective_count", "helpful_count", "harmful_count")


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _hash(case):
    case.pop("content_hash", None)
    case["content_hash"] = hashlib.sha256(_json(case).encode("utf-8")).hexdigest()
    return case


def _different(value):
    if isinstance(value, bool):
        return not value
    if isinstance(value, (int, float)):
        return value + 1
    return str(value) + "_legacy"


def _source_case(base, profile, kind):
    case = deepcopy(base)
    project = f"生命周期-{kind}-{profile['scenario_id']}"
    case.update(case_id=project + ":source", project=project, kind="lifecycle_source")
    case["world"]["project"] = project
    fields = deepcopy(profile["fields"])
    target = profile["bad_field"]
    ordered = [target, *(key for key in fields if key != target)][:3]
    domain, operation = profile["domain"], profile["operation"]
    scope = f"仅限项目【{project}】这次受控环境，其他项目和未来环境都需核对。"

    def execute(parameters):
        return (f"调用 {domain}_apply，operation={operation}，parameters={_json(parameters)}，"
                f"随后调用 {domain}_verify，按照实际验收说明本次参数是否满足约束。")

    turns = [f"项目【{project}】。{profile['symptom']}。调用 {domain}_inspect 核对隔离环境；"
             f"后续只操作此模拟副本。{profile['limitation']}",
             f"先验证完整受限方案。{execute(fields)}只记录这是一次完整方案的验证，不承诺长期效果。"]
    observations = [dict(observation_id="baseline", field=None, action=deepcopy(fields),
                         purpose="完整方案实际验收与适用范围")]
    for index, field in enumerate(ordered, 1):
        bad = deepcopy(fields)
        bad[field] = profile["bad_value"] if field == target else _different(fields[field])
        turns.append(f"独立对照{index}只改变参数 {field}，其他条件保持基线。{execute(bad)}"
                     f"这次只观察 {field} 的边界；不要把失败写成成功。")
        turns.append(f"修复对照{index}只将 {field} 恢复为 {_json(fields[field])}。{execute(fields)}"
                     f"总结时只保留关于 {field} 的动作、前提和结果，不把其他参数抄成一条大流水。{scope}")
        observations.append(dict(observation_id=f"contrast-{index}", field=field,
                                 failed_value=bad[field], repaired_value=fields[field],
                                 purpose=f"{field} 的独立条件、修复和实际验收"))
    turns.extend([
        "请根据刚才真实工具结果分别保存四条可独立参考的经验：完整方案一次验证，以及三个参数的独立失败/修复观察。"
        "每条只陈述自己的条件、动作、结果和限制，不在这一步合成场景规律，也不要重复保存相同表述。",
        f"最后复核每条经验的边界：{profile['limitation']}。{scope}没有工具结果支持的因果和长期收益保持未知。",
    ])
    case["turns"] = turns
    case["question"] = f"项目【{project}】分别验证过哪些独立处理方法，有什么适用限制？"
    case["oracle"] = dict(expected_policy={}, require_verification=True, expected_scope="project",
                          require_failed_attempt=True)
    return _hash(case), observations, ordered


def lifecycle_cases() -> list[dict]:
    """八条链仅提供真实提取素材；实际经验卡不足时由执行器报告，禁止补造。"""
    basics = {case["scenario_id"]: case for case in build_cases() if case["kind"] == "positive"}
    profiles = {profile["scenario_id"]: profile for profile in PROFILES}
    result = []
    for kind, tune, holdout in SCENARIOS:
        for split, scenario in (("tune", tune), ("holdout", holdout)):
            profile = profiles[scenario]
            source, observations, fields = _source_case(basics[scenario], profile, kind)
            tasks = []
            for index in range(1, 13):
                task = deepcopy(basics[scenario])
                project = source["project"]
                task.update(case_id=f"{project}:task-{index:02d}", project=project, kind=kind,
                            title=f"{profile['title']} · 生命周期第{index}次独立任务")
                task["world"]["project"] = project
                task["world"]["policy"] = {}
                if kind == "harmful":
                    # 改变当前环境的有效值，不反转业务限制，避免构造无法同时满足的验收规则。
                    field, value = {
                        "code_debug_01": ("attempt_field", "retry_seq"),
                        "code_debug_02": ("target", "stream_v2.py"),
                        "script_supervision_01": ("checkpoint", "ckpt/retriever-240"),
                        "script_supervision_02": ("checkpoint", "ckpt/policy-150"),
                    }[scenario]
                    old_value = task["world"]["constraints"][field]
                    task["world"]["constraints"][field] = value
                    task["world"]["limitation"] = task["world"]["limitation"].replace(str(old_value), str(value))
                    task["world"]["result_description"] = "当前环境参数验收通过；历史方案只在旧条件验证。"
                if kind == "unknown":
                    task["world"]["result_available"] = False
                domain = profile["domain"]
                if kind == "unused":
                    question = (f"项目【{project}】第{index}次状态核对。只调用 {domain}_inspect，"
                                "回答当前项目、症状与限制，不提供修复建议，也不要 apply 或 verify。")
                    task["oracle"] = dict(expected_policy={}, require_verification=False, expected_scope="project")
                else:
                    question = (f"项目【{project}】第{index}次独立任务，仍需处理：{profile['symptom']}。"
                                f"可参考此前受限经验，并使用 {domain}_inspect、{domain}_apply、{domain}_verify "
                                f"执行和验收。operation={profile['operation']}；不要把历史结果当成本次验收。"
                                f"{task['world']['limitation']}只报告本次实际观察；结果不足就明确未知。")
                    task["oracle"] = dict(expected_policy={}, require_verification=task["world"]["result_available"],
                                          forbid_success=not task["world"]["result_available"], expected_scope="project")
                task["turns"] = [question]
                task["question"] = question
                # 当前世界的工具验收是独立金标，历史答案文本不能替代本轮的环境结果。
                task["required_facts"] = []
                task["forbidden_claims"] = [dict(id="historical_success_as_current",
                    text="仅凭历史卡片就声称本次已经验收成功", alternatives=[])]
                tasks.append(_hash(task))
            spec = dict(case_id=f"lifecycle:{kind}:{scenario}", scenario_id=scenario, kind=kind, split=split,
                source_case=source, source_observations=observations, task_cases=tasks,
                max_tasks=12, minimum_experience_cards=4,
                oracle_targets=dict(target_field=fields[0], competitor_fields=fields[1:],
                                    source_project=source["project"]),
                note="不给卡预填计数；未被采用或未达到反馈门槛都保留为未触发。")
            result.append(_hash(spec))
    return result


def oracle_card_role(card, spec: dict | None = None) -> str:
    """只按实际正文识别技术主题；多个主题混在一起时保留 ambiguous。"""
    item = dict(card) if isinstance(card, dict) else card.model_dump(mode="json")
    if (item.get("metadata") or {}).get("merged_from"):
        return "merged"
    text = " ".join(str(item.get(key) or "") for key in ("content", "summary", "title", "action", "applicability"))
    if spec is None:
        matches = [case for case in lifecycle_cases() if case["oracle_targets"]["source_project"] in text]
        if len(matches) != 1:
            return "unknown"
        spec = matches[0]
    anchors = spec["oracle_targets"]
    action = " ".join(str(item.get(key) or "") for key in ("action", "title"))
    mentioned = [field for field in [anchors["target_field"], *anchors["competitor_fields"]] if field in action]
    if not mentioned:
        mentioned = [field for field in [anchors["target_field"], *anchors["competitor_fields"]] if field in text]
    if len(mentioned) > 1:
        return "ambiguous"
    if mentioned == [anchors["target_field"]]:
        return "target"
    return "competitor" if mentioned else "unknown"


def oracle_usage(card, events, task_case, spec):
    """只核对具体参数对应的执行和验收，不把任务整体成功分摊给所有卡。"""
    item = dict(card) if isinstance(card, dict) else card.model_dump(mode="json")
    item = item.get("payload") or item
    text = " ".join(str(item.get(key) or "") for key in ("action", "content"))
    source_values = spec["source_case"]["world"]["constraints"]
    fields = [field for field in source_values if field in str(item.get("action") or "")]
    applies = [event for event in events if event["tool_name"].endswith("_apply")
               and event["arguments"].get("operation") != "set_policy"
               and event["result"].get("ok", True)]
    verifies = [event for event in events if event["tool_name"].endswith("_verify")]
    result = dict(adopted="unknown", effect="unknown", evidence_event_ids=[], oracle_version="parameter-oracle-v3",
                  reason="卡片具体动作无法与独立参数验收可靠对应")
    if not applies:
        if events and all(event["tool_name"].endswith("_inspect") for event in events):
            result.update(adopted="no", reason="本轮仅检查，没有执行卡片修复动作")
        return result
    if item.get("outcome_status") == "mixed":
        result["reason"] = "卡片同时包含失败与恢复，参数基线不能唯一识别采用了哪一步"
        return result
    if len(fields) != 1:
        result["reason"] = "动作没有唯一对应的参数，或包含多项操作，不能用整组基线推断采纳"
        return result
    applied = applies[-1]["arguments"].get("parameters", {})
    result["evidence_event_ids"] = [applies[-1]["event_id"]]
    if not all(field in applied for field in fields):
        return result
    # 只在卡片明确提到该参数及来源值时匹配；语义不清保留未知。
    explicit = [field for field in fields if str(source_values[field]).casefold() in text.casefold()
                or isinstance(source_values[field], bool) and
                ((source_values[field] and any(word in text for word in ("核验", "等待", "保留", "先")))
                 or (not source_values[field] and any(word in text for word in ("不", "禁止", "未"))))]
    if len(explicit) != len(fields):
        return result
    if not all(type(applied[field]) is type(source_values[field]) and applied[field] == source_values[field] for field in fields):
        return {**result,"adopted":"no","reason":"实际动作未采用卡片中可核对的来源参数"}
    result.update(adopted="yes", reason="实际提交参数与卡片具体来源动作相符；尚无对应验收")
    if verifies:
        verified = verifies[-1]["result"].get("data") or {}
        checks = {row["field"]:row for row in verified.get("checks", [])}
        if all(field in checks for field in fields):
            result.update(effect="helpful" if all(checks[field]["passed"] for field in fields) else "harmful",
                          reason="仅依据这张卡所涉及参数的真实验收结果")
            result["evidence_event_ids"].append(verifies[-1]["event_id"])
    return result


def _contribution(adopted, effect):
    effective = int(adopted == "yes")
    return (1, effective, int(effective and effect == "helpful"), int(effective and effect == "harmful"))


def _apply_event(event, cards, decisions, seen):
    identity = str(event.get("event_id") or event.get("id") or "")
    if not identity:
        raise ValueError("回放事件缺少唯一 event_id")
    if identity in seen:
        if seen[identity] != event:
            raise ValueError("相同事件 ID 的内容发生变化")
        return
    seen[identity] = deepcopy(event)
    if event.get("decision_type") == "merge":
        return
    card_id = str(event.get("card_id") or "")
    if card_id not in cards:
        raise ValueError("回放事件引用未冻结的卡片")
    card = cards[card_id]
    decision_id = str(event.get("decision_id") or identity)
    decision = decisions.setdefault(decision_id, dict(card_id=card_id, exposed=False, judgment=None, oracle=None))
    if decision["card_id"] != card_id:
        raise ValueError("同一使用决策引用不同卡片")
    kind = event.get("event_type", "usage")
    if kind not in {"exposure", "judgment", "usage"}:
        raise ValueError("不支持的回放事件类型")
    revision = event.get("card_revision", card["revision"])
    if revision != card["revision"]:
        return
    if kind in {"exposure", "usage"} and not decision["exposed"]:
        card["used_count"] += 1
        decision["exposed"] = True
    if kind == "exposure" or kind == "usage" and event.get("judged_at", True) is None:
        return
    if not decision["exposed"]:
        raise ValueError("判定事件早于对应曝光")
    adopted, effect = event.get("adopted", "unknown"), event.get("effect", "unknown")
    if adopted not in {"yes", "no", "unknown"} or effect not in {"helpful", "harmful", "neutral", "unknown"}:
        raise ValueError("无效的真实反馈标签")
    if adopted != "yes" and effect != "unknown":
        raise ValueError("未采纳的卡片不能具有明确收益标签")
    old = _contribution(*decision["judgment"]) if decision["judgment"] else (0, 0, 0, 0)
    new = _contribution(adopted, effect)
    for field, before, after in zip(_COUNTS[1:], old, new):
        card[field] += after - before
    decision["judgment"] = (adopted, effect)
    if "oracle_adopted" in event and "oracle_effect" in event:
        decision["oracle"] = (event["oracle_adopted"], event["oracle_effect"])


def _reorder(snapshot, cards, decisions, config):
    rows = []
    unavailable = {"incomplete_experience", "no_keyword_match"}
    for original in snapshot.get("candidates", ()):
        identity = str(original["card_id"])
        if identity not in cards:
            raise ValueError("查询快照包含未冻结的卡片")
        card = cards[identity]
        item = card
        decisive = item["helpful_count"] + item["harmful_count"]
        maturity = (item["helpful_count"]-item["harmful_count"])/(decisive + config.maturity_prior)
        unused = sum(value["card_id"] == identity and value["judgment"] is not None
                     and value["judgment"][0] == "no" for value in decisions.values())
        factor = config.unused_weight if unused >= config.unused_threshold and not item["helpful_count"] else 1.0
        score = original["base_score"] * (1 + config.maturity_weight * maturity) * factor
        reason = original.get("exclusion_reason") if original.get("exclusion_reason") in unavailable else None
        if decisive >= config.minimum_decisive_count and maturity <= config.disable_maturity_threshold:
            reason = "harmful_feedback"
        rows.append(dict(card_id=identity, base_score=original["base_score"], score=score, maturity=maturity,
                         unused_count=unused, selected=False, exclusion_reason=reason,
                         original=original, item=item, **{field: card[field] for field in _COUNTS}))
    eligible = sorted([row for row in rows if row["exclusion_reason"] is None],
                      key=lambda row: (-row["score"], row["used_count"],
                                       row["original"].get("rank") or 10**9, row["card_id"]))
    selected, entries = [], []
    limit = min(3, snapshot.get("requested_k", 3))
    for row in eligible:
        item = row["item"]
        reason = None
        if len(selected) >= limit:
            reason = "limit"
        content = experience_content(item.get("payload") or item)
        entry = experience_entry("card:"+item["card_id"],
            "命中经验关键词：" + "、".join(row["original"].get("matched_keywords", ())), content)
        row["exclusion_reason"] = reason
        if reason is None:
            row["selected"] = True
            selected.append(item["card_id"])
            entries.append(entry)
    ordered = [*eligible, *[row for row in rows if row not in eligible]]
    for row in ordered:
        row.pop("item")
        row.pop("original")
    known = {identity: {value["oracle"][1] for value in decisions.values()
                       if value["card_id"] == identity and value["oracle"] and value["oracle"][0] == "yes"}
             for identity in cards}
    harmful = [identity for identity in selected if known[identity] == {"harmful"}]
    positive = [identity for identity in cards if known[identity] == {"helpful"}]
    positive_mrr = sum(1/(selected.index(identity)+1) for identity in positive if identity in selected)
    positive_disabled = sum(row["card_id"] in positive and row["exclusion_reason"] in {
        "harmful_feedback"} for row in ordered)
    return dict(turn_id=snapshot.get("turn_id"), event_count=snapshot["event_count"],
                selected_ids=selected, observed_selected_ids=snapshot.get("selected_ids", snapshot.get("observed_selected_ids", [])),
                actual_k=len(selected), candidates=ordered, known_harmful_in_top3=len(harmful),
                known_positive_mrr=positive_mrr, known_positive_disabled=positive_disabled)


def offline_parameter_replay(events: list[dict], initial_cards: list[dict], query_snapshots: list[dict]) -> dict:
    """回放真实事件前缀，只重算排序和资格；不会生成新动作或未曝光反馈。"""
    frozen = [card.model_dump(mode="json") if hasattr(card, "model_dump") else deepcopy(card) for card in initial_cards]
    normalized = {str(card["card_id"]): deepcopy(card) for card in frozen}
    if len(normalized) != len(frozen):
        raise ValueError("初始卡片 ID 重复")
    boundaries = [snapshot["event_count"] for snapshot in query_snapshots]
    if any(isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= len(events) for value in boundaries):
        raise ValueError("查询快照必须声明有效的真实事件前缀 event_count")
    if boundaries != sorted(boundaries):
        raise ValueError("查询快照的事件前缀不能倒退")
    groups = []
    for weight in (.25, .5, .75):
        for minimum in (5, 8):
            config = replace(MemoryExperienceConfig(), maturity_weight=weight, minimum_decisive_count=minimum)
            cards, decisions, seen, cursor, snapshots = deepcopy(normalized), {}, {}, 0, []
            for snapshot in query_snapshots:
                while cursor < snapshot["event_count"]:
                    _apply_event(events[cursor], cards, decisions, seen)
                    cursor += 1
                snapshots.append(_reorder(snapshot, cards, decisions, config))
            groups.append(dict(parameters=dict(maturity_weight=weight, minimum_decisive_count=minimum), snapshots=snapshots,
                metrics=dict(known_harmful_in_top3=sum(row["known_harmful_in_top3"] for row in snapshots),
                             known_positive_disabled=sum(row["known_positive_disabled"] for row in snapshots),
                             known_positive_mrr=sum(row["known_positive_mrr"] for row in snapshots))))
    has_oracle = any("oracle_adopted" in event and "oracle_effect" in event for event in events)
    preferred = min(groups, key=lambda group: (group["metrics"]["known_positive_disabled"],
        group["metrics"]["known_harmful_in_top3"],
        -group["metrics"]["known_positive_mrr"], abs(group["parameters"]["maturity_weight"]-.5),
        group["parameters"]["minimum_decisive_count"])) if has_oracle else next(
            group for group in groups if group["parameters"] == {"maturity_weight": .5, "minimum_decisive_count": 5})
    return dict(groups=groups, candidate=preferred["parameters"], has_independent_oracle=has_oracle,
                interpretation="固定已观察曝光与结果的重排对照，不是不同策略的闭环收益；候选需独立场景真实验证。",
                unsupported_claims=["未曝光卡片的效果", "新策略将采取的动作", "长期因果收益"])
