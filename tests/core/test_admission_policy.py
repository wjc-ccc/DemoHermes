"""Admission 判官决策、档位边界与先准入后 Anchor 的执行顺序。"""
import pytest

from agent.core.perception.errors import AnchorBuildError
from agent.core.perception.perception_engine import PerceptionBuilder
from agent.types.conversation import Message, Session
from agent.types.perception.admission import AdmissionConfig
from agent.types.perception.anchor import AnchorConfig
from agent.types.perception.engine import PerceptionConfig
from tests.anchor_fakes import DeterministicAnchorBuilder
from tests.core.test_perception_admission import _FakeJudge, _body, _tool_turn


@pytest.mark.parametrize("tokens, actions", [
    (0, ("keep", "trim")), (299, ("keep", "trim")),
    (300, ("trim", "trim")), (499, ("trim", "trim")),
    (500, ("trim", "defer")), (999, ("trim", "defer")),
])
def test_usage_bands_change_at_thirty_and_fifty_percent(tokens, actions):
    session = Session()
    for index, tag in enumerate(("medium", "low")):
        _tool_turn(session, "inspect", name="bash", arguments={"command": f"pytest {tag}"},
                   call_id=tag, result=_body(tag))
    session.add_message(Message(role="user", content_text="continue"))
    session.last_input_tokens = tokens
    # medium 的相关度 0.5，score=0.54；low 的相关度 0，score=0.32。
    judge = _FakeJudge({"medium": 0.55, "low": 0.4})
    result = PerceptionBuilder(context_judge=judge,
        admission_policy=AdmissionConfig(mode="active"),
        config=PerceptionConfig(anchor_config=AnchorConfig(compression_trigger_tokens=1000))).build(session)
    verdicts = {verdict.tool_call_id: verdict for verdict in session.context_verdicts.values()}
    assert tuple(verdicts[tag].action for tag in ("medium", "low")) == actions
    assert result.metrics.anchor_builder_attempts == 0


@pytest.mark.parametrize("anchor_enabled, turns, anchor_expected", [(True, 5, True), (False, 5, False), (True, 2, False)])
def test_admission_executes_before_anchor_in_the_same_build(anchor_enabled, turns, anchor_expected):
    session = Session()
    for index in range(turns):
        _tool_turn(session, "inspect", name="bash", arguments={"command": f"pytest item{index}"},
                   call_id=f"c{index}", result=_body(str(index)))
    session.add_message(Message(role="user", content_text="continue"))
    session.last_input_tokens = 1000
    anchor = DeterministicAnchorBuilder()
    events = []

    class Judge(_FakeJudge):
        def judge(self, requests):
            events.append("admission")
            return super().judge(requests)

    def build_anchor(payload):
        events.append("anchor")
        return anchor(payload)

    judge = Judge({"": 0.0})
    result = PerceptionBuilder(context_judge=judge, anchor_builder=build_anchor,
        admission_policy=AdmissionConfig(mode="active"),
        config=PerceptionConfig(anchor_config=AnchorConfig(enabled=anchor_enabled,
            compression_trigger_tokens=1000))).build(session)
    assert bool(anchor.requests) is anchor_expected
    assert judge.calls
    assert events == (["admission", "anchor"] if anchor_expected else ["admission"])
    assert result.metrics.admission_judged_count == turns
    if anchor_expected:
        assert len(result.applied_admission_message_ids) == 2
        assert all(message["content"].startswith("[上下文准入]") for turn in anchor.requests[0]["new_turns"]
                   for message in turn["messages"] if message["role"] == "tool")


def test_failed_anchor_keeps_admission_projection_and_preserves_session_originals():
    session = Session()
    for index in range(3):
        _tool_turn(session, "inspect", name="bash", arguments={"command": f"pytest item{index}"},
                   call_id=f"c{index}", result=_body(str(index)))
    session.add_message(Message(role="user", content_text="continue"))
    session.last_input_tokens = 1000

    def fail(payload):
        raise AnchorBuildError("anchor_model_error", "offline")

    judge = _FakeJudge({"": 0.0})
    result = PerceptionBuilder(context_judge=judge, anchor_builder=fail,
        admission_policy=AdmissionConfig(mode="active"),
        config=PerceptionConfig(anchor_config=AnchorConfig(compression_trigger_tokens=1000))).build(session)
    assert result.metrics.anchor_status == "raw_fallback"
    assert judge.calls
    assert all(message["content"].startswith("[上下文准入]") for message in result.messages if message["role"] == "tool")
    assert all(message.content_text.startswith("HEAD-") for message in session.messages if message.role == "tool")


@pytest.mark.parametrize("source", ["prior", "rule"])
def test_old_nonjudge_verdicts_cannot_keep_cutting_without_judgement(source):
    session = Session()
    _tool_turn(session, "inspect", name="read_file", arguments={"path": "a.py"}, call_id="old", result=_body("old"))
    _tool_turn(session, "inspect", name="read_file", arguments={"path": "a.py"}, call_id="new", result=_body("new"))
    session.add_message(Message(role="user", content_text="continue"))
    session.last_input_tokens = 100
    judge = _FakeJudge()
    perception = PerceptionBuilder(context_judge=judge, admission_policy=AdmissionConfig(mode="active"))
    perception.build(session)
    session.context_verdicts = {key: verdict.model_copy(update={"source": source, "action": "defer", "score": 0.0})
                                for key, verdict in session.context_verdicts.items()}
    result = perception.build(session)
    assert result.metrics.admission_judged_count == 2
    assert result.metrics.admission_rule_count == 0
    assert all(verdict.source == "judge" and verdict.action == "keep" for verdict in session.context_verdicts.values())
