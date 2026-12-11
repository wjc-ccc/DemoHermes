"""固定 Perception 策略：Skill 属于 P0，不存在第二套独立裁剪入口。"""
from agent.core.perception.perception_engine import PerceptionBuilder
from agent.types.conversation import Message, Session
from agent.types.skills import Skill, SkillSnapshot




_SKILLS = SkillSnapshot(selected=(Skill(name="alpha", description="description"),))


def test_skill_summary_flows_through_perception_main_path():
    session = Session(session_id="s")
    session.add_message(Message(role="user", content_text="问题"))
    result = PerceptionBuilder().build(
        session,
        snapshots=(_SKILLS,),
    )
    assert any(
        "alpha" in str(message.get("content")) for message in result.messages
    )


def test_required_skill_is_preserved_without_local_token_limit():
    session = Session(session_id="s")
    session.add_message(Message(role="user", content_text="问题"))
    result = PerceptionBuilder().build(
        session,
        snapshots=(_SKILLS,),
    )
    assert "protected_over_budget" not in result.metrics.model_dump()
    assert any("alpha" in str(message.get("content")) for message in result.messages)
