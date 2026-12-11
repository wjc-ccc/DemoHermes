from __future__ import annotations

import json
from tests.prompt_fakes import memory_output, decode_memory_input

from agent.core.memory.memory_extractor import MemoryExtractor
from agent.types.memory.review_scheduler import MemoryScheduleConfig
from agent.types.memory.scope import IdentityScope
from agent.core.memory.memory_batch_reviewer import MemoryBatchReviewer
from agent.core.memory.memory_review_worker import MemoryReviewWorker
from agent.types.memory.source import TurnRecord
from agent.types.conversation import Message
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage


class _Model:
    def __init__(self):
        self.batch_sources = []

    def chat(self, messages):
        sources = decode_memory_input(messages[-1]["content"])["sources"]
        self.batch_sources.append(tuple(source["turn_id"] for source in sources))
        if len(sources) == 1:
            return {"text": memory_output()}
        source = sources[-1]
        return {"text": memory_output([{
            "kind": "ongoing_fact", "subject": "DemoCursor", "attribute": "python_version",
            "content": "DemoCursor 使用 Python 3.11",
            "source_turn_refs": [source["turn_id"]],
        }], ensure_ascii=False)}


def _turn(storage, scope, route, index, content):
    session = storage.sessions.get_or_create(route, scope=scope)
    user = session.add_message(Message(
        message_id=f"user-{index}", role="user", content_text=content, turn_id=f"turn-{index}",
    ))
    from agent.types.conversation import now_ms
    started = now_ms()
    turn = TurnRecord(
        turn_id=f"turn-{index}", session_id=session.session_id,
        user_message_id=user.message_id,
        started_at=started, finished_at=started + 100,
        status="completed",
    )
    storage.sessions.commit_turn(session, turn, scope=scope)


def test_cross_session_batch_keeps_fixed_source_turns(tmp_path):
    model = _Model()
    storage = RuntimeStorage.open(tmp_path / "agent.db",
                                  memory_schedule_config=MemoryScheduleConfig(batch_turns=3))
    scope = IdentityScope(tenant_id="cli", user_id="u1")
    extractor = MemoryExtractor(model, storage.memory)
    worker = MemoryReviewWorker(
        storage, MemoryBatchReviewer(extractor),
        storage.review_committer,
    )
    _turn(storage, scope, "route-a", 1, "今天先讨论安排")
    assert worker.process_pending() == 0
    _turn(storage, scope, "route-a", 2, "我会继续开发项目")
    _turn(storage, scope, "route-b", 3, "我正在开发 DemoCursor，项目使用 Python 3.11。")
    assert worker.process_pending() == 1
    # 单次提取看到固定来源，跨会话也不能重读或遗漏本批轮次。
    assert model.batch_sources == [("T1", "T2", "T3")]
    cards = storage.memory.search(scope, "", statuses=("active",))
    assert len(cards) == 1
    assert cards[0].source_refs[0].source_id == "user-3"

