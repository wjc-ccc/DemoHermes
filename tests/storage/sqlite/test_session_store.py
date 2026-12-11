from __future__ import annotations

from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.types.memory.scope import IdentityScope
from agent.types.memory.source import TurnRecord
from agent.types.conversation import Message
from agent.types.perception.trace import ModelCallSummary, PerceptionBuildSummary, PerceptionTurnTrace
from agent.core.storage.sqlite.session_store import SqliteSessionStore
from agent.core.storage.sqlite.database import connect
from agent.types.memory.review_scheduler import MemoryScheduleConfig


def test_turn_facts_and_review_job_commit_atomically(tmp_path) -> None:
    db_path = tmp_path / "agent.db"
    store = RuntimeStorage.open(db_path, id_factory=lambda: "session-1",
        memory_schedule_config=MemoryScheduleConfig(batch_turns=1)).sessions
    scope = IdentityScope(tenant_id="cli", user_id="user-1")
    session = store.get_or_create("slot-1", scope=scope, channel="cli", author_id="user-1")
    user = session.add_message(Message(message_id="message-u", role="user", content_text="你好", turn_id="turn-1"))
    assistant = session.add_message(
        Message(message_id="message-a", role="assistant", content_text="你好", turn_id="turn-1")
    )
    turn = TurnRecord(
        turn_id="turn-1",
        session_id=session.session_id,
        user_message_id=user.message_id,
        started_at=1,
        finished_at=2,
        status="completed",
    )

    trace = PerceptionTurnTrace(trace_id="turn-1", builds=(PerceptionBuildSummary(
        iteration=1, calls=(ModelCallSummary(
            purpose="main", attempt=1, duration_ms=1, input_token_count=12,
            output_token_count=1, cached_input_tokens=0,
        ),),
    ),))
    store.commit_turn(session, turn, scope=scope, perception=trace)
    store.commit_turn(session, turn, scope=scope, perception=trace)

    restored = store.find("slot-1")
    assert restored is not None
    assert [message.message_id for message in restored.messages] == ["message-u", "message-a"]
    jobs=store.memory_jobs.list(job_type="extract")
    assert len(jobs)==1 and jobs[0].status=="pending" and jobs[0].input["turn_ids"]==["turn-1"]

    conn = connect(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM memory_jobs").fetchone()[0] == 1
        assert {
            row[0] for row in conn.execute("SELECT DISTINCT source_type FROM messages")
        } == {"user_authored", "assistant_authored"}
    finally:
        conn.close()

    debug_turn = store.executions.get_turn("turn-1")
    assert debug_turn is not None
    assert debug_turn["perception_trace"]["builds"][0]["calls"][0]["input_token_count"] == 12
