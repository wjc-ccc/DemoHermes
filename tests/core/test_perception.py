"""Perception 唯一 interface：加载 → 分级 → 构建。"""
from tests.perception_fakes import build_context
from types import SimpleNamespace

from agent.types.context import render_anchor
from agent.core.perception.perception_engine import PerceptionBuilder
from agent.core.perception.perception_trace import PerceptionTrace
from agent.types.perception.priority import Priority
from agent.types.perception.snapshot import ContextBlock
from agent.types.conversation import Message, Session
from tests.anchor_fakes import DeterministicAnchorBuilder




def _session(*pairs: tuple[str, str], experience: str | None = None) -> Session:
    session = Session(session_id="s")
    for role, content in pairs:
        session.add_message(Message(role=role, content_text=content))
    if experience:
        session.add_message(Message(role="user", source_type="system_injected", content_text=experience))
    return session


def _snapshots():
    blocks = [ContextBlock(kind="memory_manual", content="用户手册")]
    return (SimpleNamespace(render=lambda: tuple(blocks)),)


def test_load_grade_build_includes_experience_and_preserves_latest_user():
    session = _session(
        ("user", "旧问"),
        ("assistant", "旧答"),
        ("user", "新问"),
        experience="经验卡片：先运行测试",
    )
    result, result_anchor, result_verdicts, result_records, result_verdicts_updated = build_context(PerceptionBuilder(), session, snapshots=_snapshots(), trace_id="t1")
    text = "\n".join(str(message.get("content")) for message in result.messages)
    assert "经验卡片：先运行测试" in text
    assert "新问" in text
    assert any(
        record.priority == Priority.P0 and record.item_name.endswith(":seq:2")
        for record in result_records
    )
    assert any(
        record.kind == "memory_experience"
        and record.priority == Priority.P1
        and record.decision == "selected"
        for record in result_records
    )


def test_experience_stays_in_history_and_keeps_prefix_stable():
    session = _session(
        ("user", "旧问"),
        ("assistant", "旧答"),
        ("user", "新问"),
        experience="经验A",
    )
    first = PerceptionBuilder().build(session, snapshots=_snapshots()).messages
    session.add_message(Message(role="assistant", content_text="答复"))
    session.add_message(Message(role="user", content_text="下一问"))
    session.add_message(Message(role="user", source_type="system_injected", content_text="经验B"))
    second = PerceptionBuilder().build(session, snapshots=_snapshots()).messages
    assert first[-2:] == [{"role": "user", "content": "新问"}, {"role": "user", "content": "经验A"}]
    assert second[:len(first)] == first
    assert second[-1] == {"role": "user", "content": "经验B"}
    assert not any(m.get("role") == "system" and "经验" in str(m.get("content")) for m in second)


def test_required_context_overflow_stops_before_model_call():
    session = _session(("user", "必须保留"))
    result, result_anchor, result_verdicts, result_records, result_verdicts_updated = build_context(PerceptionBuilder(), session, trace_id="t2")
    assert any(message.get("content") == "必须保留" for message in result.messages)


def test_p2_keeps_newer_protocol_group_together_and_original_order():
    session = Session(session_id="s")
    session.add_message(Message(role="user", content_text="u1"))
    session.add_message(Message(role="assistant", content_text="a1"))
    session.add_message(Message(role="user", content_text="u2"))
    session.add_message(Message(role="assistant", content_text="a2"))
    session.add_message(Message(role="user", content_text="u3"))
    session.add_message(Message(role="assistant", content_text="a3"))
    session.last_input_tokens = 400000
    session.add_message(Message(role="user", content_text="now"))
    result, result_anchor, result_verdicts, result_records, result_verdicts_updated = build_context(PerceptionBuilder(anchor_builder=DeterministicAnchorBuilder()), session, trace_id="t3")
    contents = [message.get("content") for message in result.messages]
    assert "u2" in contents and "a2" in contents and "u3" in contents and "a3" in contents
    assert "u1" not in contents and "a1" not in contents
    assert [message["role"] for message in result.messages] == [
        "system", "system", "user", "assistant", "user", "assistant", "user"
    ]


def test_old_tool_error_moves_to_failed_anchor_decision():
    session = Session(session_id="s")
    session.add_message(Message(role="user", content_text="旧问题"))
    session.add_message(Message(
        role="tool",
        content_text="工具执行失败: boom",
        tool_call_id="c",
    ))
    session.add_message(Message(role="user", content_text="中间问题"))
    session.add_message(Message(role="assistant", content_text="中间回答"))
    session.add_message(Message(role="user", content_text="最近问题"))
    session.add_message(Message(role="assistant", content_text="最近回答"))
    session.last_input_tokens = 400000
    session.add_message(Message(role="user", content_text="现在"))
    result, result_anchor, result_verdicts, result_records, result_verdicts_updated = build_context(PerceptionBuilder(anchor_builder=DeterministicAnchorBuilder()), session, trace_id="t4")
    assert not any(message.get("role") == "tool" for message in result.messages)
    assert "[failed] 工具执行失败: boom" in render_anchor(result_anchor)
    assert result.metrics.protected_error_missing_count == 0


def test_trace_counts_one_real_turn_across_react_rebuilds():
    trace = PerceptionTrace(window=20)
    engine = PerceptionBuilder(trace=trace)
    session = _session(("user", "now"), experience="一次旧经验")
    snapshots = _snapshots()
    engine.build(session, snapshots=snapshots, trace_id="hit1")
    session.add_message(Message(role="assistant", content_text="再想一步"))
    engine.build(session, snapshots=snapshots, trace_id="hit1")
    snap = trace.snapshot()
    assert snap.n == 1
    assert snap.readback_miss_rate is None
    assert trace.latest().trace_id == "hit1"


def test_ordinary_memory_search_does_not_create_a_lazy_handle():
    trace = PerceptionTrace()
    result, result_anchor, result_verdicts, result_records, result_verdicts_updated = build_context(PerceptionBuilder(trace=trace), _session(("user", "now"), experience="经验卡片：正文"), snapshots=_snapshots(), trace_id="experience-turn")
    assert trace.snapshot().projected_count == 0
