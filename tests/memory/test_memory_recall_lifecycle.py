from __future__ import annotations

import json
from tests.prompt_fakes import memory_output, decode_memory_input
from types import SimpleNamespace

from agent.core.memory.memory_context_loader import MemoryContextLoader
from agent.core.storage.sqlite.markdown_documents import MarkdownDocuments
from agent.types.memory.scope import IdentityScope
from agent.core.memory.memory_extractor import MemoryExtractor
from agent.types.memory.review_scheduler import MemoryScheduleConfig
from agent.core.memory.memory_batch_reviewer import MemoryBatchReviewer
from agent.core.memory.memory_review_worker import MemoryReviewWorker
from agent.core.storage.sqlite.memory_retrieval import MemoryRetriever
from agent.core.perception.perception_engine import PerceptionBuilder
from agent.types.memory.source import TurnRecord
from agent.types.conversation import Message
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage


class _ExperienceModel:
    def chat(self, messages):
        sources = decode_memory_input(messages[-1]["content"])["sources"]
        source_id = sources[0]["user_message_id"]
        return SimpleNamespace(text=memory_output([{
            "kind": "reusable_experience",
            "keywords": ["pytest", "Windows", "Pydantic"],
            "applicability": "在该 Windows 项目运行 pytest 时",
            "action": "先激活项目虚拟环境再运行 pytest",
            "outcome": "该次测试成功",
            "outcome_status": "success",
            "limitations": "只在这个项目观察到一次，其他项目需核对依赖",
            "source_turn_refs": [sources[0]["turn_id"]],
        }], ensure_ascii=False))


def test_completed_turn_extraction_is_recalled_in_new_session(tmp_path):
    storage = RuntimeStorage.open(tmp_path / "agent.db",
                                  memory_schedule_config=MemoryScheduleConfig(batch_turns=1))
    scope = IdentityScope(tenant_id="cli", user_id="u1")
    session = storage.sessions.get_or_create("first", scope=scope)
    user = session.add_message(Message(
        message_id="source-user", role="user", turn_id="first-turn",
        content_text="在 Windows 项目用虚拟环境运行 pytest，Pydantic 测试通过了。",
    ))
    assistant = session.add_message(Message(
        message_id="source-assistant", role="assistant", content_text="收到。", turn_id="first-turn",
    ))
    turn = TurnRecord(
        turn_id="first-turn", session_id=session.session_id,
        user_message_id=user.message_id, started_at=1, finished_at=2,
        status="completed",
    )
    storage.sessions.commit_turn(session, turn, scope=scope)

    extractor = MemoryExtractor(_ExperienceModel(), storage.memory)
    reviewer = MemoryBatchReviewer(extractor)
    worker = MemoryReviewWorker(
        storage, reviewer, storage.review_committer,
    )
    assert worker.process_pending() == 1
    cards = storage.memory.search(scope, "", statuses=("active",))
    assert len(cards) == 1 and cards[0].source_refs[0].source_id == user.message_id

    new_session = storage.sessions.get_or_create("second", scope=scope)
    retriever = MemoryRetriever(storage.db)
    loader = MemoryContextLoader(
        tmp_path / "memory", documents=MarkdownDocuments(tmp_path / "memory", storage.db),
        experience_retriever=retriever,
    )
    snapshot = loader.freeze(scope, session_id=new_session.session_id,
                             query="Windows 项目的 pytest 怎么运行？")
    experience = snapshot.render_experience()
    assert experience and "项目虚拟环境" in experience
    assert f"card:{cards[0].card_id}" in experience
    new_session.add_message(Message(role="user", content_text="Windows 项目 pytest 怎么运行？"))
    new_session.add_message(Message(role="user", source_type="system_injected", content_text=experience))
    built = PerceptionBuilder().build(new_session, snapshots=(snapshot,))
    assert new_session.messages[-1].message_id in built.included_experience_ids
    assert cards[0].card_id in built.messages[-1]["content"]
    assert "BM25" in built.messages[-1]["content"]
    assert loader.freeze(scope, session_id=new_session.session_id,
                         query="今晚吃什么？").render_experience() is None
