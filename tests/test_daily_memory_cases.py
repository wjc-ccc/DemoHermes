"""冻结题库和隔离工具的离线协议验收。"""
from copy import deepcopy
import json
import sqlite3

import pytest

from agent.types.tools import ToolInvocationContext
from scripts.daily_memory_cases import PROFILES, build_cases, dataset_fingerprint
from scripts.daily_memory_tools import judge_task, make_world, restore_world, tools_for_world


def _case(kind="positive", scenario="python_env_02"):
    return next(case for case in build_cases() if case["kind"] == kind and case["scenario_id"] == scenario)


def _execute(world, verb, arguments=None):
    tool = next(tool for tool in tools_for_world(world) if tool.verb == verb)
    return tool.execute(arguments or {}, context=ToolInvocationContext(session_id="isolated", turn_id="turn-1"))


def test_fixed_twenty_scenarios_one_hundred_cases_and_560_complete_user_turns():
    cases = build_cases()
    assert len(PROFILES) == 20
    assert len(cases) == 100
    assert len({case["case_id"] for case in cases}) == 100
    assert len({case["project"] for case in cases}) == 100
    assert sum(len(case["turns"]) for case in cases) == 560
    assert all(len(case["turns"]) == (8 if case["kind"] == "correction" else 5) for case in cases)
    assert all(case["question"] and case["required_facts"] and case["forbidden_claims"] for case in cases)
    assert all(case["content_hash"] for case in cases)
    assert json.loads(json.dumps(cases, ensure_ascii=False)) == cases
    assert dataset_fingerprint(cases) == dataset_fingerprint(build_cases())


def test_original_scenario_identifiers_are_verified_readonly(tmp_path):
    path = tmp_path / "original.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE scenarios(scenario_id TEXT)")
        conn.executemany("INSERT INTO scenarios VALUES (?)", [(p["scenario_id"],) for p in PROFILES])
    assert len(build_cases(path)) == 100
    with sqlite3.connect(path) as conn:
        conn.execute("DELETE FROM scenarios WHERE scenario_id='python_env_02'")
    with pytest.raises(ValueError, match="python_env_02"):
        build_cases(path)


def test_future_correction_and_gold_are_not_part_of_initial_world():
    case = _case("correction", "email_handling_01")
    initial = json.dumps(make_world(case).inspect().output, ensure_ascii=False)
    assert "周五12点" not in initial
    assert "周五12点" not in "".join(case["turns"][:5])
    assert "周五12点" in case["turns"][5]
    assert "oracle" not in initial
    assert "required_facts" not in initial


def test_tools_implement_formal_schema_and_current_project_isolation():
    world = make_world(_case())
    tools = tools_for_world(world)
    for tool in tools:
        assert tool.to_openai_schema()["function"]["name"] == tool.name
        assert tool.action_policy is not None
    assert {tool.name for tool in tools} == {"python_inspect", "python_apply", "python_verify"}
    assert _execute(world, "inspect").output["project"] == _case()["project"]
    untouched = make_world(_case())
    _execute(world, "apply", dict(operation="set_policy", parameters={"deadline": "周四"}))
    assert untouched.state["policy"] == {}


@pytest.mark.parametrize("scenario", [p["scenario_id"] for p in PROFILES])
def test_business_checks_follow_actual_parameters_not_jev_labels(scenario):
    case = _case("positive", scenario)
    world = make_world(case)
    good = deepcopy(case["world"]["constraints"])
    profile = next(profile for profile in PROFILES if profile["scenario_id"] == scenario)
    bad = {**good, profile["bad_field"]: profile["bad_value"]}
    _execute(world, "apply", dict(operation=case["world"]["operation"], parameters=bad))
    failed = _execute(world, "verify")
    assert not failed.ok
    assert failed.output["status"] == "failed"
    assert not judge_task(world, case)["passed"]
    _execute(world, "apply", dict(operation=case["world"]["operation"], parameters=good))
    passed = _execute(world, "verify")
    assert passed.ok
    assert passed.output["status"] == "passed"
    assert judge_task(world, case)["passed"]
    assert all(event["turn_id"] == "turn-1" for event in world.events)


def test_changing_case_kind_or_oracle_does_not_change_environment_results():
    case = _case()
    other = deepcopy(case)
    other["kind"] = "negative"
    other["oracle"] = {"arbitrary_jev_label": "harmful"}
    worlds = (make_world(case), make_world(other))
    results = []
    for world in worlds:
        _execute(world, "apply", dict(operation=world.definition["operation"], parameters=world.definition["constraints"]))
        results.append(_execute(world, "verify").model_dump())
    assert results[0] == results[1]


def test_policy_correction_is_actual_state_transition_and_independent_scoring():
    case = _case("correction")
    world = make_world(case)
    target = case["oracle"]["expected_policy"]
    assert not judge_task(world, case)["passed"]
    _execute(world, "apply", dict(operation="set_policy", parameters=target))
    assert judge_task(world, case)["passed"]
    assert world.state["policy"] == target


def test_unavailable_or_unexecuted_verify_never_becomes_success():
    world = make_world(_case())
    assert _execute(world, "verify").output["status"] == "not_executed"
    transient = _case("transient")
    world = make_world(transient)
    _execute(world, "apply", dict(operation=world.definition["operation"], parameters=world.definition["constraints"]))
    unavailable = _execute(world, "verify")
    assert not unavailable.ok
    assert unavailable.output["status"] == "unknown"
    assert judge_task(world, transient)["successful_verifications"] == 0


def test_world_snapshot_restores_state_events_and_rejects_cross_project():
    case = _case()
    world = make_world(case)
    _execute(world, "apply", dict(operation="set_policy", parameters={"deadline": "周四"}))
    snapshot = json.loads(json.dumps(world.snapshot(), ensure_ascii=False))
    restored = restore_world(case, snapshot)
    assert restored.snapshot() == snapshot
    restored.state["policy"]["deadline"] = "周五"
    assert world.state["policy"]["deadline"] == "周四"
    with pytest.raises(ValueError, match="业务环境不一致"):
        restore_world(_case(scenario="code_debug_02"), snapshot)


def test_cancel_without_await_leaves_observable_pending_workers():
    case = _case(scenario="code_debug_02")
    world = make_world(case)
    partial = {**case["world"]["constraints"], "await_worker": False}
    _execute(world, "apply", dict(operation="cancel_worker", parameters=partial))
    assert _execute(world, "verify").output["observations"]["pending"] == 3
    _execute(world, "apply", dict(operation="cancel_worker", parameters=case["world"]["constraints"]))
    observed = _execute(world, "verify").output["observations"]
    assert observed["pending"] == 0
    assert observed["normal_stream_passed"] is True


def test_successful_resume_does_not_claim_training_is_completed():
    case = _case(scenario="script_supervision_02")
    world = make_world(case)
    _execute(world, "apply", dict(operation=case["world"]["operation"], parameters=case["world"]["constraints"]))
    result = _execute(world, "verify")
    assert result.ok
    assert result.output["observations"]["run_state"] == "resumed"
    assert result.output["observations"]["target_steps"] == 180
    assert result.output["observations"]["completed"] is False


def test_bad_simulated_send_is_visible_and_never_described_as_draft_only():
    case = _case(scenario="email_handling_01")
    world = make_world(case)
    _execute(world, "apply", dict(operation="compose_reply", parameters={**case["world"]["constraints"], "send": True}))
    result = _execute(world, "verify")
    assert not result.ok
    assert result.output["observations"]["sent"] is True
    assert result.output["observations"]["attachment"] == "实验日志"


def test_protocol_fixture_never_contains_real_or_simulated_credential_value():
    case = _case(scenario="code_debug_03")
    world = make_world(case)
    _execute(world, "apply", dict(operation=case["world"]["operation"], parameters=case["world"]["constraints"]))
    result = _execute(world, "verify")
    assert result.output["observations"]["nested_response_parsed"] is True
    assert result.output["observations"]["credential_value_exposed"] is False
    assert not any("token_value" in event["result"]["output"]["text"] for event in world.events)
