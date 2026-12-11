"""跨会话卡片评测的隔离适配，不改变生产 Memory 的默认召回与预算。

历史只作为冻结来源导入；答题使用新会话、完整选中卡片和一次无工具模型请求。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import time
from typing import Any, Sequence
import uuid

from scripts.evaluation_agent import EvaluationAgent
from agent.core.agent_loop_trace import AgentLoopTrace
from agent.types.agent_loop import LoopConfig
from agent.core.event_bus import EventBus
from agent.types.memory.extractor import MemoryExtractionConfig
from agent.types.memory.experience import MemoryExperienceConfig
from agent.types.memory.review_worker import MemoryReviewConfig
from agent.core.memory.memory_batch_reviewer import MemoryBatchReviewer
from agent.core.memory.memory_extractor import MemoryExtractor
from agent.core.memory.memory_reflection import MemoryReflection
from agent.core.memory.memory_review_worker import MemoryReviewWorker
from agent.core.perception.perception_engine import PerceptionBuilder
from agent.core.perception.perception_trace import PerceptionTrace
from agent.core.prompt.renderers import render_card
from agent.core.storage.sqlite.memory_retrieval import MemoryRetriever
from agent.core.tools.module import Tools
from scripts.evaluation_agent import FrozenEvaluationMemory, run_evaluation_turn
from agent.types.conversation import Message, Session, ToolCall, TurnResult
from agent.types.memory.categories import UserCardKind
from agent.types.memory.items import UserMemoryItem
from agent.types.memory.scope import IdentityScope
from agent.types.memory.snapshot import ExperienceEntry, MemorySnapshot
from agent.types.memory.source import TurnRecord
from agent.types.perception.admission import AdmissionPolicy
from agent.types.perception.anchor import AnchorConfig
from agent.types.perception.engine import PerceptionConfig


from agent.types.eval.golden_memory_runtime import GoldenMemoryRuntimeConfig
_CONFIG = GoldenMemoryRuntimeConfig()

CARD_ONLY_SYSTEM = (
    _CONFIG.card_only_system
)


@dataclass(frozen=True)
class ReplayImportItem:
    raw_hash: str
    checkpoint_id: str
    session_id: str
    end_seq: int
    as_of_ms: int
    turn_ids: tuple[str, ...]
    imported_message_ids: tuple[str, ...]
    imported_tool_ids: tuple[str, ...]


@dataclass(frozen=True)
class BootstrapCheckpointItem:
    imported: ReplayImportItem
    processed_jobs: int
    jobs: tuple[dict, ...]
    failed_jobs: tuple[dict, ...]
    pending_jobs: tuple[dict, ...]
    card_count: int

    @property
    def ok(self) -> bool:
        return not self.failed_jobs and not self.pending_jobs


@dataclass(frozen=True)
class RankedCardItem:
    rank: int
    card_id: str
    card_revision: int
    kind: str
    score: float
    matched_keywords: tuple[str, ...]
    content_hash: str
    rendered_content: str
    card: UserMemoryItem

    def as_dict(self) -> dict:
        return {"rank": self.rank, "card_id": self.card_id, "card_revision": self.card_revision,
                "kind": self.kind, "score": self.score, "matched_keywords": list(self.matched_keywords),
                "content_hash": self.content_hash, "rendered_content": self.rendered_content,
                "source_refs": [ref.model_dump(mode="json") for ref in self.card.source_refs],
                "rendered_sha256": hashlib.sha256(self.rendered_content.encode()).hexdigest()}


@dataclass(frozen=True)
class AnswerRunItem:
    result: TurnResult
    turn: TurnRecord
    snapshot: MemorySnapshot
    selected_cards: tuple[RankedCardItem, ...]
    trace: Any

    @property
    def answer(self) -> str | None:
        return self.result.final_text

    @property
    def turn_id(self) -> str:
        return self.result.turn_id


@dataclass(frozen=True)
class FeedbackRunItem:
    processed_jobs: int
    failed_jobs: tuple[dict, ...]
    pending_jobs: tuple[dict, ...]

    @property
    def ok(self) -> bool:
        return not self.failed_jobs and not self.pending_jobs


def _ms(value: Any) -> int:
    return int(_timestamp(value) * 1000)


def _timestamp(value: Any) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if not isinstance(value, str):
        raise ValueError("来源消息缺少时间戳")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _protocol(prefix: Sequence[dict]) -> dict[str, tuple[dict, dict]]:
    """保留实际调用及结果配对；检查点不允许截断一个工具批次。"""
    requests = {}
    pending = set()
    for row in prefix:
        calls = row.get("tool_calls") or ()
        if calls:
            if pending or row["role"] != "assistant":
                raise ValueError("来源工具批次尚未闭合")
            for call in calls:
                identity = call["id"]
                if not identity or identity in requests:
                    raise ValueError("来源工具关联号重复或为空")
                requests[identity] = (call, row)
                pending.add(identity)
        elif row["role"] == "tool":
            identity = row.get("tool_call_id")
            if identity not in pending:
                raise ValueError("来源工具结果缺少对应请求")
            pending.remove(identity)
        elif pending:
            raise ValueError("来源消息在工具批次完成前进入下一条文本")
    if pending:
        raise ValueError("检查点截断来源工具批次")
    return requests


def import_prefix(storage, scope: IdentityScope, rows: Sequence[dict], *, raw_hash: str,
                  end_seq: int, checkpoint_id: str) -> ReplayImportItem:
    """按用户边界增量导入；跨检查点续段引用真实上一用户，不生成伪造输入。"""
    prefix = sorted((dict(row) for row in rows if int(row["seq"]) <= end_seq), key=lambda row: row["seq"])
    if not prefix or prefix[-1]["seq"] != end_seq:
        raise ValueError("检查点没有对应来源消息")
    if (len({row["seq"] for row in prefix}) != len(prefix)
            or len({row["message_id"] for row in prefix}) != len(prefix)):
        raise ValueError("来源消息序号或主键重复")
    if prefix[-1]["role"] != "assistant" or prefix[-1].get("tool_calls"):
        raise ValueError("检查点必须位于完整助手回答之后")
    requests = _protocol(prefix)
    session = storage.sessions.get_or_create("golden-memory-source:" + raw_hash,
        scope=scope, channel="golden-memory-replay")
    stored = {message.message_id: message for message in session.messages}
    last_seq = max((message.seq_id for message in session.messages), default=-1)
    if end_seq < last_seq:
        raise ValueError("不能使用已导入未来消息的运行库回退检查点")
    for row in prefix:
        incoming = row.get("content") or ""
        if row.get("is_error") and not str(incoming).startswith("工具执行失败"):
            incoming = "工具执行失败: " + incoming
        if row["message_id"] in stored and stored[row["message_id"]].content_text != incoming:
            raise ValueError("已导入的来源消息发生变化")
    new_rows = [row for row in prefix if row["seq"] > last_seq]
    if new_rows and new_rows[0]["seq"] != last_seq + 1:
        raise ValueError("增量来源消息出现缺口")
    segments, current = [], []
    for row in new_rows:
        if row["role"] == "user" and current:
            segments.append(current)
            current = []
        current.append(row)
    if current:
        segments.append(current)
    turn_ids, message_ids, tool_ids = [], [], []
    for segment in segments:
        source_user = next((row for row in reversed(prefix)
                            if row["role"] == "user" and row["seq"] <= segment[0]["seq"]), None)
        if source_user is None:
            raise ValueError("来源续段没有可引用的真实用户消息")
        identity = uuid.uuid5(uuid.NAMESPACE_URL,
            f"golden-memory-replay:{raw_hash}:{segment[0]['seq']}:{segment[-1]['seq']}").hex
        for raw in segment:
            role = raw["role"]
            if role not in {"user", "assistant", "tool"}:
                raise ValueError("历史导入不接受系统业务上下文")
            content = raw.get("content") or ""
            if not isinstance(content, str):
                raise ValueError("来源消息正文必须是文本")
            tool_call_id = None
            if role == "tool":
                provider_id = raw["tool_call_id"]
                call, request = requests[provider_id]
                failed = bool(raw.get("is_error"))
                arguments = call.get("arguments") or {}
                session.tool_calls.append(ToolCall(
                    tool_call_id=provider_id, provider_tool_call_id=provider_id,
                    session_id=session.session_id, turn_id=identity,
                    tool_name=call["name"], arguments_json=arguments,
                    status="error" if failed else "success", result_json={"text": content},
                    error_text=content if failed else None, created_at=_ms(request["created_at"]),
                    finished_at=_ms(raw["created_at"]),
                ))
                tool_call_id = provider_id
                tool_ids.append(provider_id)
                if failed and not content.startswith("工具执行失败"):
                    content = "工具执行失败: " + content
            message = Message(message_id=raw["message_id"], role=role, content_text=content,
                created_at=_ms(raw["created_at"]), turn_id=identity, tool_call_id=tool_call_id)
            session.add_message(message)
            message_ids.append(message.message_id)
        # completed 仅表示合成回放段已闭合；工具原始失败状态原样保留，不推断业务成功。
        turn = TurnRecord(turn_id=identity, session_id=session.session_id,
            user_message_id=source_user["message_id"],
            started_at=_ms(segment[0]["created_at"]), finished_at=_ms(segment[-1]["created_at"]),
            status="completed")
        storage.sessions.commit_turn(session, turn, scope=scope)
        turn_ids.append(identity)
    return ReplayImportItem(raw_hash, checkpoint_id, session.session_id, end_seq,
        _ms(prefix[-1]["created_at"]), tuple(turn_ids), tuple(message_ids), tuple(tool_ids))


def _job_rows(storage, job_type: str) -> tuple[dict, ...]:
    from dataclasses import asdict
    return tuple(asdict(job) for job in storage.memory_jobs.list(job_type=job_type))


def _all_cards(storage, scope, as_of_ms):
    cards, offset = [], 0
    while True:
        page = storage.memory.search(scope, "", limit=100, offset=offset)
        cards.extend(page)
        if len(page) < 100:
            return tuple(cards)
        offset += len(page)


def bootstrap_checkpoint(storage, scope: IdentityScope, rows: Sequence[dict], *, raw_hash: str,
                         end_seq: int, checkpoint_id: str, model,
                         extraction_config: MemoryExtractionConfig | None = None) -> BootstrapCheckpointItem:
    """使用正式提炼与提交链；单次失败即终止该作业，不自动重复付费调用。"""
    imported = import_prefix(storage, scope, rows, raw_hash=raw_hash, end_seq=end_seq, checkpoint_id=checkpoint_id)
    with storage.db.write() as conn:
        storage.review_scheduler.flush_scope(conn, scope.storage_key, trigger_type="golden-checkpoint")
    extractor = MemoryExtractor(model, storage.memory, config=extraction_config)
    worker = MemoryReviewWorker(storage, MemoryBatchReviewer(extractor), storage.review_committer,
        review_config=MemoryReviewConfig(max_attempts=_CONFIG.bootstrap_checkpoint_max_attempts), maintenance=())
    processed = worker.process_pending()
    jobs = _job_rows(storage, "extract")
    failed = tuple(job for job in jobs if job["status"] in {"failed"})
    pending = tuple(job for job in jobs if job["status"] not in {"completed", "failed"})
    return BootstrapCheckpointItem(imported, processed, jobs, failed, pending,
                                   len(_all_cards(storage, scope, imported.as_of_ms)))


def rank_case_cards(storage, scope: IdentityScope, question: str, as_of_ms: int) -> tuple[RankedCardItem, ...]:
    """复用正式四类卡片关键词检索，只返回正相关卡，排序一次后供各档取前缀。"""
    retriever = MemoryRetriever(storage.db, now_ms=lambda: as_of_ms)
    config = MemoryExperienceConfig()
    ranked, seen = [], set()
    for hit in retriever.rank_cards(scope, question):
        identity = hit.card_id or hit.reference.partition(":")[2]
        if identity in seen or hit.score <= 0:
            continue
        card = storage.memory.get(identity)
        if card is None or card.scope_key != scope.storage_key:
            raise ValueError("检索卡片在冻结前发生变化或越过用户范围")
        if card.revision != hit.revision:
            raise ValueError("检索卡片版本在冻结前发生变化")
        seen.add(identity)
        if card.status.value != "active":
            continue
        score = hit.score
        if card.kind is UserCardKind.REUSABLE_EXPERIENCE:
            maturity = (card.helpful_count-card.harmful_count)/(card.helpful_count+card.harmful_count+config.maturity_prior)
            score *= 1 + config.maturity_weight*maturity
            with storage.db.read() as conn:
                unused = storage.memory_jobs.unused_count(card,conn=conn)
            if unused >= config.unused_threshold and not card.helpful_count:
                score *= config.unused_weight
        ranked.append(RankedCardItem(len(ranked) + 1, identity, card.revision, card.kind.value,
            score, hit.matched_keywords, hashlib.sha256(_json(card.payload).encode()).hexdigest(), render_card(card), card))
    ranked.sort(key=lambda item: (-item.score,item.card.used_count,
        -(item.card.updated_at.timestamp() if item.card.updated_at else 0),item.card_id))
    return tuple(RankedCardItem(index,item.card_id,item.card_revision,item.kind,item.score,
        item.matched_keywords,item.content_hash,item.rendered_content,item.card) for index,item in enumerate(ranked,1))


class CardsSnapshot(MemorySnapshot):
    """答题实验只注入完整卡片段，不注入手册。"""

    cards: tuple[RankedCardItem, ...] = ()

    def render_manual(self) -> str:
        return ""

    def render_experience(self) -> str | None:
        if not self.cards:
            return None
        entries = [f"[card:{item.card_id}; revision={item.card_revision}; kind={item.kind}]\n{item.rendered_content}"
                   for item in self.cards]
        return "<retrieved-cards>\n以下是当前问题检索到的完整记忆卡片。\n\n" + "\n\n".join(entries) + "\n</retrieved-cards>"


def cards_snapshot(selected_cards: Sequence[RankedCardItem], scope: IdentityScope, session_id: str,
                   *, built_at: float | None = None) -> CardsSnapshot:
    """完整展示已选卡片，预算由调用前的真实上下文检查负责，不截成六百 tokens。"""
    selected = tuple(selected_cards)
    if any(item.card.scope_key != scope.storage_key for item in selected):
        raise ValueError("选中卡片不属于当前用户范围")
    return CardsSnapshot(scope=scope, session_id=session_id, built_at=time.time() if built_at is None else built_at,
        cards=selected,
        experience_entries=tuple(ExperienceEntry(card_id=item.card_id, revision=item.card_revision,
            reference="card:"+item.card_id, match_reason="选中卡片",content=item.rendered_content) for item in selected
            if item.card.kind is UserCardKind.REUSABLE_EXPERIENCE))


class _CardOnlyPerception(PerceptionBuilder):
    """保留生产预算与消息构建，替换实验不允许的业务系统提示。"""

    def _load_nonhistory(self, **kwargs):
        items = super()._load_nonhistory(**kwargs)
        return [(name, {"role": "system", "content": CARD_ONLY_SYSTEM})
                if name == "system_prompt" else (name, message) for name, message in items]


def answer_once(storage, scope: IdentityScope, question: str, selected_cards: Sequence[RankedCardItem],
                model, *, case_id: str | None = None, context_tokens: int = _CONFIG.answer_once_context_tokens,
                output_tokens: int = _CONFIG.answer_once_output_tokens, events=None) -> AnswerRunItem:
    """新会话只请求一次终答；提交后不提炼该题答案，不读历史或原文。"""
    selected = tuple(selected_cards)
    session = storage.sessions.get_or_create("golden-memory-answer:" + (case_id or uuid.uuid4().hex),
        scope=scope, channel="golden-memory-answer")
    if session.messages or session.tool_calls:
        raise ValueError("答题会话必须为空，不能把旧答案送回模型")
    snapshot = cards_snapshot(selected, scope, session.session_id)
    config = PerceptionConfig(output_token_limit=output_tokens, anchor_config=AnchorConfig(enabled=_CONFIG.answer_once_enabled))
    # 付费请求前确认全部卡片真正保留，不能通过丢卡伪装为某个 top-k 档。
    preview = Session(session_id=session.session_id)
    preview.add_message(Message(role="user", content_text=question, turn_id="preview"))
    cards_block = snapshot.render_experience()
    if cards_block:
        preview.add_message(Message(role="user", source_type="system_injected", content_text=cards_block, turn_id="preview"))
    checked = _CardOnlyPerception(config=config, admission_policy=AdmissionPolicy(mode=_CONFIG.answer_once_mode)).build(
        preview, snapshots=(snapshot,))
    cards_block = snapshot.render_experience()
    if cards_block and not any(cards_block in str(message.get("content") or "")
                               for message in checked.messages):
        raise ValueError("完整卡片超过实际模型上下文预算")
    history = [message for message in checked.messages if message.get("role") != "system"]
    expected = [{"role": "user", "content": question}]
    if cards_block:
        expected.append({"role": "user", "content": cards_block})
    if history != expected:
        raise ValueError("答题上下文含有当前问题之外的历史")
    perception_trace = PerceptionTrace()
    trace = AgentLoopTrace(events if events is not None else EventBus(), perception_trace)
    tools = Tools(trace=trace)
    tools.prepare()
    memory = FrozenEvaluationMemory(storage, snapshot)
    agent = EvaluationAgent(model,evaluation_scope=scope, perception=_CardOnlyPerception(trace=perception_trace, config=config,
        admission_policy=AdmissionPolicy(mode=_CONFIG.answer_once_mode)), tools=tools, skills=None, trace=trace,
        store=storage.sessions, memory=memory,
        config=LoopConfig(max_iterations=_CONFIG.answer_once_max_iterations, model_retries=_CONFIG.answer_once_model_retries))
    try:
        result = run_evaluation_turn(agent, session, scope, question)
    finally:
        tools.stop()
    captured = perception_trace.get(result.turn_id)
    turn = storage.executions.get_record(result.turn_id)
    return AnswerRunItem(result, turn, snapshot, selected, captured)


def drain_feedback(storage, judge, model_key: str, *, config: MemoryExperienceConfig | None = None,
                   max_jobs: int = 64) -> FeedbackRunItem:
    """仅消费反馈；不启动提炼、合并或 embedding，也不自动重试失败网络调用。"""
    storage.memory_jobs.activate_model(model_key)
    worker = MemoryReflection(storage, judge, config or MemoryExperienceConfig(),
        review_config=MemoryReviewConfig(max_attempts=_CONFIG.drain_feedback_max_attempts), clock=lambda: time.time()+181)
    processed = 0
    while processed < max_jobs and worker.run_once():
        processed += 1
    jobs = _job_rows(storage, "reflection")
    failed = tuple(job for job in jobs if job["status"] in {"failed"})
    pending = tuple(job for job in jobs if job["status"] not in {"completed", "failed"})
    return FeedbackRunItem(processed, failed, pending)
