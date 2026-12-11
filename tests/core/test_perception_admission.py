"""条目级上下文准入：通过 PerceptionBuilder / AgentLoop 公开接口验证。"""
from __future__ import annotations
from tests.perception_fakes import build_context
import json

import httpx
import pytest

from tests.agent_fakes import make_agent, run_agent_turn
from agent.types.context import AdmissionVerdict
from agent.types.perception.admission import AdmissionPolicy
from agent.types.perception.anchor import AnchorConfig
from agent.types.perception.engine import PerceptionConfig
from agent.core.perception.errors import ContextJudgeError
from agent.types.perception.judge import ContextJudgeRequest, ContextJudgeResult
from agent.core.perception.perception_engine import PerceptionBuilder
from agent.core.perception.perception_judge import SystemOneContextJudge
from agent.core.perception.perception_admission import mark_readback_miss
from agent.types.conversation import Message, Session, ToolCall
from agent.types.model import ModelResponse, ToolCallRequest
from agent.core.tools.base import Tool
from agent.types.tools import ToolCallResult
from tests.agent_fakes import ToolSet
from tests.anchor_fakes import DeterministicAnchorBuilder

_BIG = 5000
_PREFIX = "[上下文准入]"




class _FakeJudge:
    """按调用描述中的关键词返回需要度，并记录每次请求。"""

    id = "fake"

    def __init__(self, needs: dict[str, float] | None = None, *, fail: bool = False):
        """needs: 调用描述子串 -> P(still needed)。"""
        self.needs = needs or {}
        self.fail = fail
        self.calls: list[list[ContextJudgeRequest]] = []

    def judge(self, requests):
        """失败模式抛 ContextJudgeError，否则逐条回答。"""
        self.calls.append(list(requests))
        if self.fail:
            raise ContextJudgeError("timeout")
        return [
            ContextJudgeResult(
                item_id=request.item_id,
                kind="log",
                still_needed=next(
                    (p for key, p in self.needs.items() if key in request.call), 0.95
                ),
            )
            for request in requests
        ]


def _tool_turn(
    session: Session,
    user_text: str,
    *,
    name: str,
    arguments: dict,
    call_id: str,
    result: str,
    error: bool = False,
) -> None:
    """追加一个完整历史轮次：user → tool_call → tool 结果 → assistant。"""
    session.add_message(Message(role="user", content_text=user_text))
    session.add_message(Message(role="assistant", content_text=""))
    text = f"工具执行失败: {result}" if error else result
    session.tool_calls.append(ToolCall(
        tool_call_id=call_id, provider_tool_call_id=call_id, session_id=session.session_id,
        tool_name=name, arguments_json=arguments,
        status="error" if error else "success", result_json={"text": text}, error_text=result if error else None,
    ))
    session.add_message(Message(role="tool", content_text=text, tool_call_id=call_id))
    session.add_message(Message(role="assistant", content_text=f"{user_text} 完成"))
    session.last_input_tokens = 300000


def _body(tag: str, size: int = _BIG) -> str:
    """可辨认首尾的长工具输出。"""
    return f"HEAD-{tag} " + ("x" * size) + f" TAIL-{tag}"


def _build(session, *, mode="active", judge=None, cap=None, usage=None, builder=None):
    """Use fixed provider usage to select the admission band."""
    if any(message.role == "assistant" for message in session.messages):
        session.last_input_tokens = int(1000 * (usage or 0))
    return build_context(PerceptionBuilder(
        anchor_builder=builder or DeterministicAnchorBuilder(),
        context_judge=judge,
        admission_policy=AdmissionPolicy(mode=mode),
        config=PerceptionConfig(anchor_config=AnchorConfig(compression_trigger_tokens=1000)),
    ), session, trace_id="adm")


def _tool_contents(result) -> dict[str, str]:
    """tool_call_id -> 发给模型的工具消息正文。"""
    return {
        message["tool_call_id"]: message["content"]
        for message in result.messages
        if message.get("role") == "tool"
    }


def test_injected_experience_is_not_counted_as_user_turn_or_goal():
    session = Session(session_id="s")
    _tool_turn(session, "old question", name="bash", arguments={}, call_id="c1", result=_body("old"))
    session.add_message(Message(role="user", content_text="current question"))
    session.add_message(Message(role="user", source_type="system_injected", content_text="injected experience one"))
    judge = _FakeJudge()
    builder = PerceptionBuilder(
        admission_policy=AdmissionPolicy(mode="active", min_age_turns=2), context_judge=judge,
    )
    result, result_anchor, result_verdicts, result_records, result_verdicts_updated = build_context(builder, session)
    assert result.metrics.admission_candidates == 0
    assert judge.calls == []

    session.add_message(Message(role="assistant", content_text="answer"))
    session.add_message(Message(role="user", content_text="next question"))
    session.add_message(Message(role="user", source_type="system_injected", content_text="injected experience two"))
    builder.build(session)
    request = judge.calls[0][0]
    assert request.age_turns == 2
    assert request.goal == "old question\n\ncurrent question\n\nnext question"


def _three_zone_session() -> Session:
    """三条互不相关的长结果，后续对话不再提及其参数。"""
    session = Session(session_id="s")
    _tool_turn(session, "看看 alpha", name="bash", arguments={"command": "pytest alphakeep"},
               call_id="c_keep", result=_body("keep"))
    _tool_turn(session, "看看 beta", name="bash", arguments={"command": "pytest betatrim"},
               call_id="c_trim", result=_body("trim"))
    _tool_turn(session, "看看 gamma", name="bash", arguments={"command": "pytest gammadefer"},
               call_id="c_defer", result=_body("defer"))
    session.add_message(Message(role="user", content_text="继续"))
    return session


# "pytest" 仍出现在之后的调用里，前两条相关度 0.5：keep≈0.82、trim≈0.42、defer≈0.04。
_THREE_ZONE_NEEDS = {"alphakeep": 0.9, "betatrim": 0.4, "gammadefer": 0.05}


def test_off_mode_is_identical_to_no_admission():
    """off 时不判、不改、不产出定案。"""
    session = _three_zone_session()
    judge = _FakeJudge(_THREE_ZONE_NEEDS)
    baseline, baseline_anchor, baseline_verdicts, baseline_records, baseline_verdicts_updated = _build(session, mode="off", usage=0.75)
    result, result_anchor, result_verdicts, result_records, result_verdicts_updated = _build(session, mode="off", judge=judge, usage=0.75)

    assert result.messages == baseline.messages
    assert judge.calls == []
    assert result_verdicts == {} and result_verdicts_updated is False


@pytest.mark.parametrize("mode", ["active", "shadow"])
@pytest.mark.parametrize("usage", [0.0, 0.1, 0.3, 0.49])
def test_admission_judges_below_compression_usage_threshold(mode, usage):
    """即使用量为零，也对符合条件的历史工具结果产生定案。"""
    judge = _FakeJudge(_THREE_ZONE_NEEDS)
    result, result_anchor, result_verdicts, result_records, result_verdicts_updated = _build(_three_zone_session(), mode=mode, judge=judge, usage=usage)

    assert len(judge.calls) == 1
    assert result.metrics.admission_judged_count == 3
    assert {verdict.tool_call_id: verdict.action for verdict in result_verdicts.values()} == {
        "c_keep": "keep", "c_trim": "trim", "c_defer": "defer",
    }
    assert result.metrics.anchor_builder_attempts == 0
    if mode == "shadow":
        assert all(not content.startswith(_PREFIX) for content in _tool_contents(result).values())


@pytest.mark.parametrize("threshold", [400_000, None])
def test_admission_judges_without_provider_usage_or_compression(threshold):
    """API 未报告 usage、或关闭自动压缩时，准入仍执行。"""
    session = _three_zone_session()
    session.last_input_tokens = None
    judge = _FakeJudge(_THREE_ZONE_NEEDS)
    result, result_anchor, result_verdicts, result_records, result_verdicts_updated = build_context(PerceptionBuilder(
        context_judge=judge,
        admission_policy=AdmissionPolicy(mode="active"),
        config=PerceptionConfig(anchor_config=AnchorConfig(compression_trigger_tokens=threshold)),
    ), session)

    assert result.metrics.admission_judged_count == 3
    assert len(result_verdicts) == 3
    assert result.metrics.anchor_builder_attempts == 0


def test_each_build_judges_new_candidates_without_rejudging_stored_verdicts():
    """每次构建处理新增候选，已有定案继续复用。"""
    session = _three_zone_session()
    judge = _FakeJudge(_THREE_ZONE_NEEDS)
    first, first_anchor, first_verdicts, first_records, first_verdicts_updated = _build(session, judge=judge, usage=0.0)
    session.context_verdicts = dict(first_verdicts)
    _tool_turn(session, "看看 delta", name="bash", arguments={"command": "pytest delta"},
               call_id="c_new", result=_body("new"))
    session.add_message(Message(role="user", content_text="继续"))

    second, second_anchor, second_verdicts, second_records, second_verdicts_updated = _build(session, judge=judge, usage=0.0)

    assert [len(batch) for batch in judge.calls] == [3, 1]
    assert second.metrics.admission_judged_count == 1
    assert len(second_verdicts) == 4


def test_three_probability_zones_map_to_keep_trim_defer():
    """高需要度保留全文，中间裁剪首尾，低需要度移出并给出读回引用。"""
    session = _three_zone_session()
    result, result_anchor, result_verdicts, result_records, result_verdicts_updated = _build(session, judge=_FakeJudge(_THREE_ZONE_NEEDS), usage=0.75)
    contents = _tool_contents(result)

    assert contents["c_keep"] == _body("keep")
    assert contents["c_trim"].startswith(_PREFIX) and "HEAD-trim" in contents["c_trim"] and contents["c_trim"].endswith("TAIL-trim")
    assert _PREFIX in contents["c_trim"] and len(contents["c_trim"]) < len(_body("trim"))
    assert contents["c_defer"].startswith(_PREFIX)
    assert "tool:c_defer" in contents["c_defer"]
    actions = {verdict.tool_call_id: verdict.action for verdict in result_verdicts.values()}
    assert actions == {"c_keep": "keep", "c_trim": "trim", "c_defer": "defer"}
    assert result.metrics.admission_trimmed_count == 1
    assert result.metrics.admission_deferred_count == 1
    users = [m["content"] for m in result.messages if m.get("role") == "user"]
    assert users == ["看看 alpha", "看看 beta", "看看 gamma", "继续"]


def test_readback_hint_degrades_without_memory_read():
    """没有 memory_read 工具时，占位符提示重新执行而不是给引用。"""
    session = _three_zone_session()
    result, result_anchor, result_verdicts, result_records, result_verdicts_updated = build_context(PerceptionBuilder(
        context_judge=_FakeJudge(_THREE_ZONE_NEEDS),
        admission_policy=AdmissionPolicy(mode="active", readback=False),
    ), session)
    deferred = _tool_contents(result)["c_defer"]
    assert "memory_read" not in deferred and "重新执行" in deferred


def test_shadow_records_verdicts_without_changing_messages():
    """shadow 产出同样的定案和 Trace，但发给模型的消息与 off 完全一致。"""
    session = _three_zone_session()
    off, off_anchor, off_verdicts, off_records, off_verdicts_updated = _build(session, mode="off", usage=0.75)
    shadow, shadow_anchor, shadow_verdicts, shadow_records, shadow_verdicts_updated = _build(session, mode="shadow", judge=_FakeJudge(_THREE_ZONE_NEEDS), usage=0.75)

    assert shadow.messages == off.messages
    assert shadow_verdicts_updated is True
    assert shadow.metrics.admission_mode == "shadow"
    assert shadow.metrics.admission_deferred_count == 1
    noted = {r.admission_action for r in shadow_records if r.admission_action}
    assert noted == {"keep", "trim", "defer"}


def test_superseded_read_still_requires_judge_verdict():
    """同一文件再次读取也不自动移出旧结果，两条都必须送判。"""
    session = Session(session_id="s")
    _tool_turn(session, "读 a", name="read_file", arguments={"path": "./pkg/a.py"},
               call_id="old", result=_body("old"))
    _tool_turn(session, "再读 a", name="read_file", arguments={"path": "pkg/a.py"},
               call_id="new", result=_body("new"))
    session.add_message(Message(role="user", content_text="继续"))
    judge = _FakeJudge()

    result, result_anchor, result_verdicts, result_records, result_verdicts_updated = _build(session, judge=judge, usage=0.75)
    contents = _tool_contents(result)
    by_call = {verdict.tool_call_id: verdict for verdict in result_verdicts.values()}

    assert contents["old"] == _body("old")
    assert contents["new"] == _body("new")
    assert all(verdict.source == "judge" and verdict.action == "keep" for verdict in by_call.values())
    assert sum(len(batch) for batch in judge.calls) == 2
    assert result.metrics.admission_rule_count == 0


def test_judge_failure_keeps_originals_without_prior_verdicts():
    """判官超时只记失败，保留原文，不生成兜底定案。"""
    session = _three_zone_session()
    baseline, baseline_anchor, baseline_verdicts, baseline_records, baseline_verdicts_updated = _build(session, mode="off", usage=0.75)
    result, result_anchor, result_verdicts, result_records, result_verdicts_updated = _build(session, judge=_FakeJudge(fail=True), usage=0.75)

    assert result.metrics.admission_judge_failures == 1
    assert result.messages == baseline.messages
    assert result_verdicts == {} and not result_verdicts_updated
    assert result.metrics.admission_trimmed_count == result.metrics.admission_deferred_count == 0


def test_missing_judge_skips_rules_and_cached_projection_for_this_build():
    session = _three_zone_session()
    first, first_anchor, first_verdicts, first_records, first_verdicts_updated = _build(session, judge=_FakeJudge(_THREE_ZONE_NEEDS), usage=0.75)
    session.context_verdicts = first_verdicts
    _tool_turn(session, "repeat", name="bash", arguments={"command": "pytest gammadefer"},
               call_id="repeat", result=_body("repeat"))
    session.add_message(Message(role="user", content_text="continue"))
    baseline, baseline_anchor, baseline_verdicts, baseline_records, baseline_verdicts_updated = _build(session, mode="off", usage=0.75)
    result, result_anchor, result_verdicts, result_records, result_verdicts_updated = _build(session, usage=0.75)

    assert result.messages == baseline.messages
    assert result_verdicts == first_verdicts
    assert not result_verdicts_updated
    assert result.metrics.admission_candidates == 4
    assert result.metrics.admission_rule_count == 0
    assert result.applied_admission_message_ids == ()


def test_missing_judge_makes_no_new_verdict_and_can_retry_next_build():
    session = _three_zone_session()
    skipped, skipped_anchor, skipped_verdicts, skipped_records, skipped_verdicts_updated = _build(session, usage=0.75)
    assert skipped_verdicts == {}
    assert not skipped_verdicts_updated
    assert skipped.metrics.admission_judged_count == 0
    retried, retried_anchor, retried_verdicts, retried_records, retried_verdicts_updated = _build(session, judge=_FakeJudge(_THREE_ZONE_NEEDS), usage=0.75)
    assert retried.metrics.admission_judged_count == 3


def test_missing_judge_does_not_defer_superseded_results_by_rule():
    session = Session(session_id="no-judge-rule")
    for call_id in ("old", "new"):
        _tool_turn(session, "read", name="read_file", arguments={"path": "a.py"},
                   call_id=call_id, result=_body(call_id))
    session.add_message(Message(role="user", content_text="continue"))
    result, result_anchor, result_verdicts, result_records, result_verdicts_updated = _build(session, usage=0.75)
    assert result.metrics.admission_candidates == 2
    assert result.metrics.admission_rule_count == 0
    assert result_verdicts == {}
    assert _tool_contents(result) == {call_id: _body(call_id) for call_id in ("old", "new")}


def test_zero_judge_limit_keeps_originals_without_calling_judge():
    judge = _FakeJudge()
    session = _three_zone_session()
    result, result_anchor, result_verdicts, result_records, result_verdicts_updated = build_context(PerceptionBuilder(context_judge=judge,
        admission_policy=AdmissionPolicy(mode="active", max_judged=0)), session)
    assert judge.calls == []
    assert result_verdicts == {} and not result_verdicts_updated


@pytest.mark.parametrize("failure", [ContextJudgeError("timeout"), RuntimeError("offline")])
def test_judge_unavailable_skips_rules_and_stored_projection(failure):
    session = _three_zone_session()
    first, first_anchor, first_verdicts, first_records, first_verdicts_updated = _build(session, judge=_FakeJudge(_THREE_ZONE_NEEDS), usage=0.75)
    session.context_verdicts = first_verdicts
    _tool_turn(session, "repeat", name="bash", arguments={"command": "pytest gammadefer"},
               call_id="repeat", result=_body("repeat"))
    session.add_message(Message(role="user", content_text="continue"))

    class Unavailable:
        def judge(self, requests):
            raise failure

    result, result_anchor, result_verdicts, result_records, result_verdicts_updated = _build(session, judge=Unavailable(), usage=0.75)
    assert result.messages == _build(session, mode="off", usage=0.75)[0].messages
    assert result_verdicts == first_verdicts
    assert not result_verdicts_updated
    assert result.metrics.admission_judge_failures == 1
    assert result.metrics.admission_rule_count == 0


def test_missing_neededness_skips_only_unanswered_results_without_fallback():
    session = _three_zone_session()

    class PartialJudge:
        def judge(self, requests):
            return [ContextJudgeResult(item_id=request.item_id, kind="log", still_needed=None)
                    for request in requests[:1]]

    result, result_anchor, result_verdicts, result_records, result_verdicts_updated = _build(session, judge=PartialJudge(), usage=0.75)
    assert result_verdicts == {} and not result_verdicts_updated
    assert result.messages == _build(session, mode="off", usage=0.75)[0].messages


def test_partial_judge_keeps_unanswered_results_and_retries_them_next_build():
    session = _three_zone_session()

    class PartialJudge:
        def judge(self, requests):
            return [ContextJudgeResult(item_id=requests[0].item_id, still_needed=0.0)]

    result, result_anchor, result_verdicts, result_records, result_verdicts_updated = _build(session, judge=PartialJudge(), usage=0.75)
    assert len(result_verdicts) == 1
    decided = next(iter(result_verdicts.values()))
    assert decided.source == "judge" and decided.action == "defer"
    original = _tool_contents(_build(session, mode="off", usage=0.75)[0])
    assert all(content == original[call_id] for call_id, content in _tool_contents(result).items()
               if call_id != decided.tool_call_id)
    session.context_verdicts = result_verdicts
    judge = _FakeJudge()
    retried, retried_anchor, retried_verdicts, retried_records, retried_verdicts_updated = _build(session, judge=judge, usage=0.75)
    assert retried.metrics.admission_judged_count == 2
    assert len(retried_verdicts) == 3


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -0.1, 1.1])
def test_invalid_judge_neededness_keeps_originals(value):
    class InvalidJudge:
        def judge(self, requests):
            return [ContextJudgeResult(item_id=request.item_id, still_needed=value)
                    for request in requests]

    session = _three_zone_session()
    result, result_anchor, result_verdicts, result_records, result_verdicts_updated = _build(session, judge=InvalidJudge(), usage=0.75)
    assert result_verdicts == {}
    assert result.messages == _build(session, mode="off", usage=0.75)[0].messages


def test_legacy_prior_verdicts_are_rejudged_instead_of_reused():
    session = _three_zone_session()
    old, old_anchor, old_verdicts, old_records, old_verdicts_updated = _build(session, judge=_FakeJudge(_THREE_ZONE_NEEDS), usage=0.75)
    session.context_verdicts = {key: value.model_copy(update={"source": "prior"})
                                for key, value in old_verdicts.items()}
    judge = _FakeJudge()
    result, result_anchor, result_verdicts, result_records, result_verdicts_updated = _build(session, judge=judge, usage=0.75)
    assert result.metrics.admission_judged_count == 3
    assert all(value.source == "judge" and value.action == "keep" for value in result_verdicts.values())


def test_full_result_call_arguments_and_user_goals_reach_judge_http_request():
    session = Session(session_id="full-judge")
    goal = "GOAL-BEGIN\n" + "g" * 1000 + "\nGOAL-END"
    arguments = {"command": "x" * 1200 + "ARGUMENT-END", "nested": {"tail": "NESTED-END"}}
    full_result = json.dumps({"head": "BEGIN", "middle": "m" * 7000, "tail": "RESULT-END"})
    _tool_turn(session, goal, name="bash", arguments=arguments, call_id="full", result=full_result)
    for i in range(4):
        session.add_message(Message(role="user", content_text=f"followup-{i}"))
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"answers": {"n1": {"noul": 0.95}}})

    result, result_anchor, result_verdicts, result_records, result_verdicts_updated = _build(session, judge=_jev(handler), usage=0.75)
    state = seen[0]["state"]
    assert state["i1"]["result"] == full_result
    assert state["i1"]["call"] == "bash " + json.dumps(arguments, ensure_ascii=False, sort_keys=True)
    assert goal in state["goal"]
    assert all(f"followup-{i}" in state["goal"] for i in range(4))
    assert next(iter(result_verdicts.values())).source == "judge"


def test_tool_errors_are_never_admitted():
    """报错结果必须原文进入（Anchor 也依赖它进入 failed decisions）。"""
    session = Session(session_id="s")
    _tool_turn(session, "跑一下", name="bash", arguments={"command": "make zeta"},
               call_id="err", result=_body("err"), error=True)
    session.add_message(Message(role="user", content_text="继续"))

    result, result_anchor, result_verdicts, result_records, result_verdicts_updated = _build(session, judge=_FakeJudge({"zeta": 0.0}), usage=0.75)

    assert _tool_contents(result)["err"] == f"工具执行失败: {_body('err')}"
    assert result_verdicts == {} and result.metrics.admission_candidates == 0


def test_verdicts_stick_across_builds_without_rejudging():
    """定案写回 Session 后下一次构建直接复用，不再调用判官。"""
    session = _three_zone_session()
    judge = _FakeJudge(_THREE_ZONE_NEEDS)
    first, first_anchor, first_verdicts, first_records, first_verdicts_updated = _build(session, judge=judge, usage=0.75)
    session.context_verdicts = dict(first_verdicts)

    second, second_anchor, second_verdicts, second_records, second_verdicts_updated = _build(session, judge=judge, usage=0.75)

    assert len(judge.calls) == 1
    assert second_verdicts_updated is False
    assert _tool_contents(second) == _tool_contents(first)


def test_higher_usage_band_escalates_stored_verdict_without_rejudging():
    """用量进入更高档时只按已存分数升级 trim → defer。"""
    session = _three_zone_session()
    judge = _FakeJudge({**_THREE_ZONE_NEEDS, "betatrim": 0.3})
    first, first_anchor, first_verdicts, first_records, first_verdicts_updated = _build(session, judge=judge, usage=0.4)
    session.context_verdicts = dict(first_verdicts)

    escalated, escalated_anchor, escalated_verdicts, escalated_records, escalated_verdicts_updated = _build(session, judge=judge, usage=0.5)
    by_call = {verdict.tool_call_id: verdict for verdict in escalated_verdicts.values()}

    assert len(judge.calls) == 1
    assert by_call["c_trim"].action == "defer"
    assert escalated_verdicts_updated is True


def test_anchor_build_uses_admission_projection_and_validates_against_raw_history():
    """Anchor 使用准入投影，来源和 digest 仍按原文校验，下一轮可复用。"""
    session = Session(session_id="s")
    _tool_turn(session, "第一次跑", name="bash", arguments={"command": "pytest repeat"},
               call_id="r1", result=_body("r1"))
    _tool_turn(session, "第二次跑", name="bash", arguments={"command": "pytest repeat"},
               call_id="r2", result=_body("r2"))
    for index in range(8):
        _tool_turn(session, f"第{index}步", name="bash",
                   arguments={"command": f"pytest step{index}"},
                   call_id=f"s{index}", result=_body(f"s{index}"))
    session.add_message(Message(role="user", content_text="继续"))
    builder = DeterministicAnchorBuilder()
    judge = _FakeJudge({"": 0.0})

    first, first_anchor, first_verdicts, first_records, first_verdicts_updated = _build(session, judge=judge, usage=1.0, builder=builder)
    assert first.metrics.anchor_status == "created"
    sent = [
        message["content"]
        for turn in builder.requests[0]["new_turns"]
        for message in turn["messages"]
        if message["role"] == "tool"
    ]
    assert sent[0].startswith(_PREFIX)
    assert judge.calls
    assert first.metrics.admission_judged_count == 10

    session.context_anchor = first_anchor
    session.context_verdicts = dict(first_verdicts)
    second, second_anchor, second_verdicts, second_records, second_verdicts_updated = _build(session, judge=judge, usage=1.0, builder=builder)

    assert second.metrics.anchor_error_code is None
    assert second.metrics.anchor_status in {"reused", "extended"}


def test_readback_miss_pins_full_text():
    """读回被移出的结果即判错：钉住为全文，计入误判数。"""
    session = _three_zone_session()
    first, first_anchor, first_verdicts, first_records, first_verdicts_updated = _build(session, judge=_FakeJudge(_THREE_ZONE_NEEDS), usage=0.75)
    verdicts, pinned = mark_readback_miss(first_verdicts, "tool:c_defer",
                                         applied_message_ids=first.applied_admission_message_ids)
    session.context_verdicts = verdicts

    second, second_anchor, second_verdicts, second_records, second_verdicts_updated = _build(session, judge=_FakeJudge(_THREE_ZONE_NEEDS), usage=0.75)

    assert pinned is not None and pinned.missed and pinned.action == "keep"
    assert _tool_contents(second)["c_defer"] == _body("defer")
    # Rebuilding does not recount a historical miss; Loop records the readback event once.
    assert second.metrics.admission_missed_count == 0
    assert mark_readback_miss(verdicts, "tool:c_keep")[1] is None
    assert mark_readback_miss(verdicts, "message:c_trim")[1] is None


class _MemoryRead(Tool):
    name = "memory_read"
    parameters = {"type": "object", "properties": {"reference": {"type": "string"}}}

    def execute(self, arguments, *, context):
        return ToolCallResult(ok=True, output={"text": "原文"}, readback_reference=arguments.get("reference"))


class _ReadbackModel:
    """第一次读回被移出的结果，拿到后结束。"""

    def chat(self, messages, tools=None, **kwargs):
        if messages[-1].get("role") == "tool":
            return ModelResponse(text="好了")
        return ModelResponse(tool_calls=[ToolCallRequest(
            id="rb", name="memory_read", arguments={"reference": "tool:c_defer"},
        )])


def test_agent_loop_pins_verdict_when_model_reads_back():
    """AgentLoop 在 memory_read 命中被移出的结果时钉住定案并发事件。"""
    from agent.core.event_bus import EventBus

    session = _three_zone_session()
    first, first_anchor, first_verdicts, first_records, first_verdicts_updated = _build(session, judge=_FakeJudge(_THREE_ZONE_NEEDS), usage=0.75)
    session.context_verdicts = dict(first_verdicts)
    session.messages.pop()
    registry = ToolSet()
    registry.register(_MemoryRead())
    bus = EventBus()
    inbox = bus.subscribe()

    result = run_agent_turn(make_agent(
        model=_ReadbackModel(), tools=registry, event_bus=bus,
        context_judge=_FakeJudge(_THREE_ZONE_NEEDS),
        admission_policy=AdmissionPolicy(mode="active"),
    ), session, Message(role="user", content_text="继续"))

    by_call = {verdict.tool_call_id: verdict for verdict in session.context_verdicts.values()}
    events = [inbox.get_nowait().type for _ in range(inbox.qsize())]
    assert result.completed
    assert by_call["c_defer"].missed is True and by_call["c_defer"].action == "keep"
    assert "context_admission_miss" in events


def test_session_round_trip_keeps_valid_verdicts_and_drops_broken():
    """定案随 Session payload 持久化；损坏条目不阻断恢复。"""
    verdict = AdmissionVerdict(message_id="m1", tool_call_id="c1", action="defer", score=0.1, source="judge")
    restored = Session.model_validate({
        **Session(session_id="s").model_dump(mode="json", exclude={"context_verdicts"}),
        "context_verdicts": {"m1": verdict.model_dump(mode="json"), "m2": {"action": "bogus"}},
    })

    assert restored.context_verdicts == {"m1": verdict}


_ENDPOINT = "https://judge.example/v1/systemone"


def _jev(handler, **kwargs) -> SystemOneContextJudge:
    """用 MockTransport 替换网络；端点与模型显式注入。"""
    options = {"base_url": _ENDPOINT, "model": "judge-model", **kwargs}
    return SystemOneContextJudge(
        api_key="k-test", client=httpx.Client(transport=httpx.MockTransport(handler)), **options
    )


def _request(index: int) -> ContextJudgeRequest:
    return ContextJudgeRequest(
        item_id=f"m{index}", goal="修复失败的测试", call=f"bash pytest t{index}",
        result_text="FAILED ...", result_chars=8000, age_turns=2, calls_since=3,
    )


def test_jev_speaks_system_one_and_parses_answers():
    """一次请求：共享 state，每条 choice + noul 两题；choice 的 other 视为无答案。"""
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"answers": {
            "k1": {"choice": "log", "probabilities": {"log": 0.9}},
            "n1": {"noul": 0.12},
            "k2": {"choice": "other"},
            "n2": {"noul": 1.7},
        }})

    results = _jev(handler).judge([_request(1), _request(2)])
    body = json.loads(seen[0].content)

    assert seen[0].url == _ENDPOINT
    assert seen[0].headers["authorization"] == "Bearer k-test"
    assert body["model"] == "judge-model"
    assert body["state"]["goal"] == "修复失败的测试"
    assert body["state"]["i1"]["call"] == "bash pytest t1"
    assert body["questions"]["n1"]["type"] == "noul"
    assert "other" in body["questions"]["k1"]["criteria"]
    assert results == [
        ContextJudgeResult(item_id="m1", kind="log", still_needed=0.12),
        ContextJudgeResult(item_id="m2", kind=None, still_needed=None),
    ]


def test_jev_batches_requests_and_keeps_order():
    """超过 batch_size 时切成多次请求，结果顺序与输入一致。"""
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        state = json.loads(request.content)["state"]
        calls.append(state)
        count = len([key for key in state if key.startswith("i")])
        return httpx.Response(200, json={"answers": {
            f"n{index}": {"noul": 0.5} for index in range(1, count + 1)
        }})

    requests = [_request(index) for index in range(10)]
    results = _jev(handler, batch_size=4).judge(requests)

    assert len(calls) == 3
    assert [result.item_id for result in results] == [request.item_id for request in requests]


def test_system_one_http_errors_become_stable_codes():
    """HTTP 错误转成稳定错误码，信息来自响应体而不含密钥。"""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "bad key"}})

    with pytest.raises(ContextJudgeError) as caught:
        _jev(handler).judge([_request(1)])

    assert caught.value.code == "http_401" and caught.value.detail == "bad key"


def test_jev_respects_eight_question_limit_with_large_batch_setting():
    sizes = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sizes.append(len(body["questions"]))
        if len(body["questions"]) > 8:
            return httpx.Response(422, json={"error": {"message": "At most 8 questions per request."}})
        return httpx.Response(200, json={"answers": {
            name: {"noul": 0.4} for name in body["questions"] if name.startswith("n")
        }})

    requests = [_request(index) for index in range(9)]
    results = _jev(handler, batch_size=8).judge(requests)
    assert sorted(sizes) == [2, 8, 8]
    assert [result.item_id for result in results] == [request.item_id for request in requests]


def test_system_one_requires_injected_endpoint_and_model():
    """Adapter 不带任何默认端点或模型。"""
    with pytest.raises(ValueError):
        SystemOneContextJudge(api_key="k", base_url="", model="m")
    with pytest.raises(ValueError):
        SystemOneContextJudge(api_key="k", base_url=_ENDPOINT, model="")


def test_provider_builds_judge_from_jev_config(monkeypatch):
    """provider 决定端点、模型与超时；没有 key 时不构造判官。"""
    from agent.core import provider

    monkeypatch.setattr(provider, "JEVMODEL_API_KEY", None)
    assert provider.build_context_judge() is None

    monkeypatch.setattr(provider, "JEVMODEL_API_KEY", "k-test")
    monkeypatch.setattr(provider, "JEV_BASE_URL", provider.JEV_OPENROUTER_BASE_URL)
    monkeypatch.setattr(provider, "JEV_MODEL", "~typesafe/jev-latest")
    judge = provider.build_context_judge()

    assert isinstance(judge, SystemOneContextJudge)
    assert judge.id == "systemone:openrouter.ai:~typesafe/jev-latest"


def test_provider_admission_mode_falls_back_to_shadow(monkeypatch):
    """非法 CONTEXT_ADMISSION_MODE 按 shadow 处理。"""
    from agent.core import provider

    monkeypatch.setattr(provider, "CONTEXT_ADMISSION_MODE", "bogus")
    assert provider.build_admission_policy().mode == "shadow"
    monkeypatch.setattr(provider, "CONTEXT_ADMISSION_MODE", "active")
    assert provider.build_admission_policy().mode == "active"
