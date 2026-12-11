"""生命周期题目和离线参数回放不请求模型，不伪造未曝光反馈。"""
from scripts.daily_memory_lifecycle import lifecycle_cases, offline_parameter_replay, oracle_card_role
from agent.types.memory.items import UserMemoryItem, content_sha256
from agent.types.memory.scope import IdentityScope
from scripts.daily_memory_tools import make_world
from agent.core.storage.sqlite.memory_retrieval import MemoryRetriever
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
import pytest


def _card(identity):
    text = f"{identity}：pytest使用项目虚拟环境，一次验证通过。"
    return UserMemoryItem(card_id=identity,kind="reusable_experience",scope_key=IdentityScope(user_id="eval").storage_key,
        payload=dict(applicability="pytest缺少依赖",action="项目虚拟环境",outcome="一次通过",limitations="仅本项目",outcome_status="success"),keywords=("pytest",)).model_dump(mode="json")


def test_lifecycle_cases_are_frozen_complete_and_do_not_seed_cards():
    cases = lifecycle_cases()
    assert len(cases) == 8 and len({case["scenario_id"] for case in cases}) == 8
    assert {case["kind"] for case in cases} == {
        "positive", "harmful", "unused", "unknown"}
    assert {case["split"] for case in cases} == {"tune", "holdout"}
    for case in cases:
        assert 5 <= len(case["source_case"]["turns"]) <= 10
        assert len(case["task_cases"]) == 12
        assert len(case["source_observations"]) >= 4
        assert "cards" not in case and "counts" not in case
        assert all(task["world"]["operation"] == case["source_case"]["world"]["operation"] for task in case["task_cases"])
    assert cases == lifecycle_cases()


def test_real_content_role_is_ambiguous_instead_of_guessed():
    spec = lifecycle_cases()[0]
    target = spec["oracle_targets"]["target_field"]
    competitor = spec["oracle_targets"]["competitor_fields"][0]
    assert oracle_card_role({"action": f"只调整{target}", "content": spec["source_case"]["project"]}) == "target"
    assert oracle_card_role({"action": f"同时调整{target}和{competitor}", "content": spec["source_case"]["project"]}) == "ambiguous"
    assert oracle_card_role({"content": "没有可以识别的来源"}) == "unknown"


def test_replay_has_six_groups_and_respects_event_prefix_and_idempotency():
    cards = [_card("a"), _card("b")]
    event = dict(event_id="one", decision_id="d1", event_type="usage", card_id="a", turn_id="t1",
        adopted="yes", effect="helpful", oracle_adopted="yes", oracle_effect="helpful")
    queries = [dict(turn_id="q0", query="pytest", event_count=0, candidates=[dict(card_id="a", base_score=10, matched_keywords=["pytest"]),
                                dict(card_id="b", base_score=10, matched_keywords=["pytest"])]),
               dict(turn_id="q1", query="pytest", event_count=2, candidates=[dict(card_id="a", base_score=10, matched_keywords=["pytest"]),
                                dict(card_id="b", base_score=10, matched_keywords=["pytest"])])]
    result = offline_parameter_replay([event, event], cards, queries)
    assert len(result["groups"]) == 6
    for group in result["groups"]:
        before, after = group["snapshots"]
        assert all(row["helpful_count"] == 0 for row in before["candidates"])
        rows = {row["card_id"]: row for row in after["candidates"]}
        assert rows["a"]["helpful_count"] == 1 and rows["a"]["used_count"] == 1
        assert rows["b"]["judge_count"] == rows["b"]["used_count"] == 0


def test_late_judgment_does_not_leak_into_earlier_replay():
    cards = [_card("a")]
    events = [dict(event_id="exposure", decision_id="d", event_type="exposure", card_id="a", turn_id="t"),
              dict(event_id="judge", decision_id="d", event_type="judgment", card_id="a", turn_id="t",
                   adopted="yes", effect="harmful")]
    queries = [dict(turn_id=f"q{count}", query="pytest", event_count=count,
                    candidates=[dict(card_id="a", base_score=10, matched_keywords=["pytest"])]) for count in (1, 2)]
    groups = offline_parameter_replay(events, cards, queries)["groups"]
    for group in groups:
        assert group["snapshots"][0]["candidates"][0]["harmful_count"] == 0
        assert group["snapshots"][1]["candidates"][0]["harmful_count"] == 1


def test_world_constraints_change_only_for_intended_negative_tracks():
    for spec in lifecycle_cases():
        historical = spec["source_case"]["world"]
        world = make_world(spec["task_cases"][0])
        world.apply(historical["operation"], historical["constraints"])
        result = world.verify()
        if spec["kind"] in {"harmful", "merge_harmful"}:
            assert result.output["status"] == "failed"
        elif spec["kind"] in {"unknown", "merge_unknown"}:
            assert result.output["status"] == "unknown"
        else:
            assert result.output["status"] == "passed"


def test_current_negative_world_has_a_valid_business_solution():
    for spec in lifecycle_cases():
        if spec["kind"] not in {"harmful", "merge_harmful"}:
            continue
        case = spec["task_cases"][0]
        world = make_world(case)
        world.apply(case["world"]["operation"], case["world"]["constraints"])
        result = world.verify()
        assert result.output["status"] == "passed"
        if case["world"]["operation"] == "fix_retry_logs":
            assert len(set(result.output["observations"]["request_ids"])) == 1


def test_mixed_experience_is_not_attributed_to_a_single_source_baseline():
    from scripts.daily_memory_lifecycle import oracle_usage
    spec = lifecycle_cases()[0]
    case = spec["task_cases"][0]
    event = dict(tool_name="python_apply", arguments={"operation":case["world"]["operation"],
        "parameters":spec["source_case"]["world"]["constraints"]}, result={"ok":True}, event_id="apply")
    result = oracle_usage({"action":"先失败后恢复", "outcome_status":"mixed"}, [event], case, spec)
    assert result["adopted"] == result["effect"] == "unknown"


def test_replay_default_agrees_with_the_formal_retriever_and_never_mutates_inputs(tmp_path):
    from copy import deepcopy
    storage = RuntimeStorage.open(tmp_path / "agent.db")
    scope = IdentityScope(user_id="eval")
    for identity in ("a", "b", "c", "d"):
        storage.memory.put(UserMemoryItem.model_validate(_card(identity)))
    initial = [item.model_dump(mode="json") for item in storage.memory.search(scope, "")]
    snapshot = MemoryRetriever(storage.db).explain_recall(scope, "pytest")
    snapshot.update(turn_id="t", event_count=0)
    before = deepcopy((initial, snapshot))
    result = offline_parameter_replay([], initial, [snapshot])
    default = next(group for group in result["groups"] if group["parameters"] == {
        "maturity_weight": .5, "minimum_decisive_count": 5})
    assert default["snapshots"][0]["selected_ids"] == snapshot["selected_ids"]
    assert before == (initial, snapshot)


def test_replay_rejects_conflicting_events_and_backward_cutoffs():
    card = _card("a")
    event = dict(event_id="same", card_id="a", adopted="yes", effect="helpful")
    snapshot = dict(event_count=2, query="pytest", candidates=[])
    with pytest.raises(ValueError, match="内容发生变化"):
        offline_parameter_replay([event, {**event, "effect": "harmful"}], [card], [snapshot])
    with pytest.raises(ValueError, match="不能倒退"):
        offline_parameter_replay([event], [card], [{**snapshot, "event_count": 1}, {**snapshot, "event_count": 0}])
