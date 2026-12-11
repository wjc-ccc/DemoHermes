"""最小卡片协议的真实数据库夹具，不模拟存储事务。"""
import time
import uuid
from agent.types.conversation import Message, ToolCall
from agent.types.memory.source import TurnRecord
from agent.types.memory.items import UserMemoryItem, CardSourceRefItem, make_slot_key
from agent.types.memory.categories import UserCardKind


def turn(
    storage,
    scope,
    text="Atlas项目用项目虚拟环境运行pytest，12 passed，仅验证一次。",
    *,
    finished=None,
    completed=True,
    session=None,
    tool=False,
    exposure=None,
):
    session = session or storage.sessions.get_or_create(str(uuid.uuid4()), scope=scope)
    now = int(time.time() * 1000) if finished is None else int(finished)
    identity = str(uuid.uuid4())
    user = session.add_message(Message(role="user", content_text=text, created_at=now, turn_id=identity))
    if tool:
        session.add_message(Message(
            role="assistant", content_text="使用项目虚拟环境执行测试。", iteration=1, turn_id=identity,
        ))
        call = ToolCall(tool_call_id=str(uuid.uuid4()), tool_name="run_tests", arguments_json={"interpreter": "project/.venv/python", "project": "Atlas"}, status="success", session_id=session.session_id, turn_id=identity, result_json={**({} or {}), "text": "项目虚拟环境运行pytest，12 passed，导入错误消失。"})
        session.tool_calls.append(call)
        session.add_message(Message(
            role="tool", content_text=call.text, tool_call_id=call.tool_call_id, turn_id=identity,
        ))
    session.add_message(Message(
        role="assistant",
        content_text="使用项目虚拟环境后12 passed；仅限该项目。",
        iteration=2 if tool else 1,
        turn_id=identity,
    ))
    if exposure is not None:
        user.memory_exposures.append(dict(
            card_id=exposure.card_id,
            card_revision=exposure.revision,
            model_key="test:model",
            card_content="\n".join(exposure.payload.values()),
            context=dict(first_iteration=1, after_seq=user.seq_id),
        ))
    record = TurnRecord(
        turn_id=identity,
        session_id=session.session_id,
        user_message_id=user.message_id,
        started_at=now,
        finished_at=now,
        status="completed" if completed else "failed",
    )
    storage.sessions.commit_turn(session, record, scope=scope)
    return record, session


def card(
    storage,
    scope,
    *,
    subject="Atlas",
    experience=True,
    identity=None,
    source=None,
    words=None,
):
    kind = UserCardKind.REUSABLE_EXPERIENCE if experience else UserCardKind.ONGOING_FACT
    payload = (
        dict(
            subject=subject,
            applicability=f"{subject}项目Windows上pytest缺少模块",
            action="先核对解释器，然后用项目虚拟环境运行pytest",
            outcome="12 passed，导入错误消失",
            limitations="仅在这台Windows验证一次，不修改全局Python依赖",
            outcome_status="success",
        )
        if experience
        else dict(subject=subject, attribute="截止时间", content=f"{subject}截止时间周三18:00")
    )
    item = UserMemoryItem(
        card_id=identity or str(uuid.uuid4()),
        scope_key=scope.storage_key,
        kind=kind,
        slot_key=None if experience else make_slot_key(kind, subject, "截止时间"),
        payload=payload,
        keywords=words or (subject, "pytest", "虚拟环境"),
        source_refs=(CardSourceRefItem(source_type="message", source_id=source),)
        if source
        else (),
    )
    return storage.memory.put(item)


def reflection(
    storage,
    scope,
    item,
    *,
    adopted="yes",
    effect="helpful",
    model="test:model",
    now=None,
):
    record, session = turn(storage, scope, tool=True)
    with storage.db.write() as conn:
        identity = storage.memory_jobs.record_exposure(
            conn,
            scope=scope,
            card_id=item.card_id,
            card_revision=item.revision,
            turn_id=record.turn_id,
            model_key=model,
            visible_content="\n".join(item.payload.values()),
            first_iteration=1,
            after_seq=session.messages[0].seq_id,
        )
    job = storage.memory_jobs.claim(job_type="reflection", now=now)
    assert job.job_id == identity
    result = dict(
        adopted=adopted,
        effect=effect,
        evidence_refs=["tool:" + session.tool_calls[0].tool_call_id],
        reason="独立事件",
    )
    storage.memory_jobs.complete_reflection(job, result, now=now)
    return job, result
