"""Select worthwhile cards from complete, bounded source groups."""
from __future__ import annotations
import json
import time
import uuid
from collections.abc import Callable
from dataclasses import replace
from pydantic import ValidationError
from agent.types.conversation import Session
from agent.core.memory.retrieval_terms import _contains, _specific_keyword, _terms
from agent.core.memory.memory_claim_evidence import (
    experience_outcome_signals,
    confirmed_event_schedule,
)
from agent.types.memory.categories import UserCardKind
from agent.types.memory.extraction import (
    MemoryExtractionBatch,
    MemoryExtractionIssue,
    MemoryProposal,
    MemorySkip,
    MEMORY_EXTRACTOR_VERSION,
)
from agent.types.memory.scope import scope_of
from agent.types.memory.source import TurnRecord
from agent.types.perception.trace import (
    ModelCallSnapshot,
    normalized_usage,
    response_metadata,
)
from agent.types.memory.extractor import MemoryExtractionConfig
from agent.types.prompt import PromptConfig
from agent.core.prompt.renderers import render_memory_input
from agent.core.model.call_options import structured_call_options
from .memory_draft_resolver import resolve_draft, resolve_skip

_STABLE_KINDS = (UserCardKind.PROFILE, UserCardKind.STABLE_PREFERENCE)
_RELATED_KINDS = (UserCardKind.ONGOING_FACT, UserCardKind.REUSABLE_EXPERIENCE)


class MemoryExtractionError(Exception):
    """Model/request failures retry the fixed source job."""

    def __init__(self, message, *, model_calls=(), raw_response=None):
        super().__init__(message)
        self.model_calls = tuple(model_calls)
        self.raw_response = raw_response


class MemoryExtractor:
    version = MEMORY_EXTRACTOR_VERSION

    def __init__(
        self,
        model,
        memory_store,
        *,
        id_factory: Callable[[], str] | None = None,
        config: MemoryExtractionConfig | None = None,
        evidence_config=None, retrieval_config=None, prompt_config=None, validation_config=None,
    ):
        self._model = model
        self._memory_store = memory_store
        self._id_factory = id_factory or (lambda: str(uuid.uuid4()))
        self.config = config or MemoryExtractionConfig()
        self.prompts = prompt_config or PromptConfig()
        from agent.types.memory.validation import MemoryValidationConfig
        self.validation_config = validation_config or MemoryValidationConfig()
        self.evidence_config = evidence_config
        self.retrieval_config = retrieval_config

    def extract_batch(
        self, turns: tuple[TurnRecord, ...], sessions: tuple[Session, ...]
    ) -> MemoryExtractionBatch:
        if not turns or len(turns) != len(sessions):
            raise ValueError("提炼批次必须包含对应的轮次与会话")
        if any(turn.status != "completed" for turn in turns):
            raise ValueError("只能提炼正常完成的轮次")
        if any(session.scope_key != sessions[0].scope_key for session in sessions):
            raise ValueError("批次不能跨用户 scope")
        if self._model is None:
            raise MemoryExtractionError("后台记忆提炼模型不可用")

        message_ids = {turn.user_message_id for turn in turns}
        context_message_ids = {
            message.message_id
            for turn, session in zip(turns, sessions)
            for message in session.messages
            if message.turn_id == turn.turn_id and message.role == "assistant"
        }
        tool_ids = {
            tool.tool_call_id
            for turn, session in zip(turns, sessions)
            for tool in session.tool_calls
            if tool.turn_id == turn.turn_id
            and not tool.tool_name.startswith("memory_")
        }
        sources = []
        for turn_number, (turn, session) in enumerate(zip(turns, sessions), 1):
            user = next(
                (
                    m
                    for m in session.messages
                    if m.message_id == turn.user_message_id and m.role == "user"
                ),
                None,
            )
            if user is None:
                raise MemoryExtractionError("批次用户消息缺失")
            sources.append(
                {
                    "turn_id": turn.turn_id,
                    "session_id": turn.session_id,
                    "turn_ref": f"T{turn_number}",
                    "session_ref": f"S{next(i for i,t in enumerate(turns,1) if t.session_id==turn.session_id)}",
                    "user_message_id": user.message_id,
                    "user_text": user.content_text or "",
                    "occurred_at": user.created_at,
                    "assistant": [
                        {"message_id": m.message_id, "text": m.content_text or ""}
                        for m in session.messages
                        if m.turn_id == turn.turn_id and m.role == "assistant"
                        and m.status != "failed"
                    ],
                    "tools": [
                        {
                            "tool_call_id": tool.tool_call_id,
                            "name": tool.tool_name,
                            "status": tool.status,
                            "result": tool.text or tool.error_text or "",
                            "arguments": dict(tool.arguments_json or {}),
                        }
                        for tool in session.tool_calls
                        if tool.turn_id == turn.turn_id
                        and tool.tool_call_id in tool_ids
                    ],
                }
            )
        cards = _existing_card_views(
            self._memory_store, scope_of(sessions[-1]), [s["user_text"] for s in sources], config=self.config, retrieval_config=self.retrieval_config
        )
        groups, cards = _prompt_groups(
            sources,
            cards,
            config=self.config,
        )
        proposals, issues, skipped, calls = [], [], [], []
        seen = set()
        for group in groups:
            messages = [
                {"role": "system", "content": self.prompts.render_memory_extraction(max_keywords=self.validation_config.max_keywords)},
                {"role": "user", "content": render_memory_input(group, cards)},
            ]
            from .memory_trace import trace_operation
            with trace_operation("memory.extract_group", inputs=dict(sources=group, existing_cards=cards),
                    turn_ids=tuple(dict.fromkeys(source["turn_id"] for source in group))) as evidence:
                body = self._request(messages, calls)
                evidence["outputs"] = body
            for index, item in enumerate(body["cards"]):
                identity = f"invalid:{len(calls)}:{index}"
                try:
                    proposal = resolve_draft(
                        item, group, cards, scope_of(sessions[-1]), identity=self._id_factory(), evidence_config=self.evidence_config
                    )
                    key = (
                        proposal.kind,
                        json.dumps(
                            proposal.payload, ensure_ascii=False, sort_keys=True
                        ),
                        tuple(
                            (ref.source_type, ref.source_id)
                            for ref in proposal.source_refs
                        ),
                        tuple(
                            (
                                span["source_type"],
                                span["source_id"],
                                span.get("source_field"),
                                span["offset"],
                                span["length"],
                            )
                            for span in proposal.source_fragments
                        ),
                    )
                    if key in seen:
                        continue  # Overlapping source fragments must not create duplicate cards.
                    seen.add(key)
                    proposals.append(proposal)
                except (KeyError, TypeError, ValueError, ValidationError) as exc:
                    detail = (
                        "; ".join(
                            ".".join(map(str, error["loc"])) + ":" + error["type"]
                            for error in exc.errors()
                        )
                        if isinstance(exc, ValidationError)
                        else str(exc)
                    )
                    issues.append(
                        MemoryExtractionIssue(
                            proposal_id=identity,
                            code="invalid_model_item",
                            detail=detail,
                        )
                    )
            for index, item in enumerate(body["skipped"]):
                try:
                    decision = resolve_skip(item, group)
                    if decision not in skipped:
                        skipped.append(decision)
                except (TypeError, ValueError, ValidationError) as exc:
                    issues.append(
                        MemoryExtractionIssue(
                            proposal_id=f"invalid-skip:{len(calls)}:{index}",
                            code="invalid_skip_decision",
                            detail="; ".join(".".join(map(str, error["loc"])) + ":" + error["type"]
                                for error in exc.errors()) if isinstance(exc, ValidationError) else str(exc)[:self.config.error_detail_chars],
                        )
                    )
        return MemoryExtractionBatch(
            proposals=tuple(proposals),
            issues=tuple(issues),
            skipped=tuple(skipped),
            model_calls=tuple(calls),
        )

    def _request(self, messages, calls, *, purpose="memory"):
        started = time.time()
        response = None
        failure = None
        try:
            response = self._model.chat(
                messages, **structured_call_options(self._model)
            )
        except Exception as exc:
            failure = exc
        finally:
            finished = time.time()
            usage = dict(
                getattr(response, "usage", None)
                or (response.get("usage", {}) if isinstance(response, dict) else {})
            )
            incoming, outgoing = normalized_usage(usage)
            calls.append(
                ModelCallSnapshot(
                    attempt=len(calls) + 1,
                    purpose=purpose,
                    provider=getattr(self._model, "name", None),
                    model=getattr(self._model, "model_name", None),
                    started_at=started,
                    finished_at=finished,
                    duration_ms=max(0, int((finished - started) * 1000)),
                    usage=usage,
                    input_token_count=incoming,
                    output_token_count=outgoing,
                    error=str(failure) if failure else None,
                    **response_metadata(response),
                )
            )
            from .memory_trace import record_model_call
            record_model_call(calls[-1])
        if failure is not None:
            raise MemoryExtractionError("后台记忆模型调用失败", model_calls=calls) from failure
        raw = getattr(response, "text", None)
        if raw is None and isinstance(response, dict):
            raw = response.get("text") or response.get("content")
        try:
            text = raw.strip() if isinstance(raw, str) else ""
            if text.startswith("```json\n") and text.endswith("```"):
                text = text[8:-3].strip()
            elif text.startswith("```\n") and text.endswith("```"):
                text = text[4:-3].strip()
            body = json.loads(text)
        except (ValueError, TypeError) as exc:
            calls[-1] = calls[-1].model_copy(update={"error": "invalid_json"})
            raise MemoryExtractionError(
                "模型输出不是 JSON", model_calls=calls, raw_response=raw
            ) from exc
        if (
            not isinstance(body, dict)
            or set(body) != {"cards", "skipped"}
            or not isinstance(body["cards"], list)
            or not isinstance(body["skipped"], list)
        ):
            calls[-1] = calls[-1].model_copy(
                update={"error": "invalid_extraction_contract"}
            )
            raise MemoryExtractionError(
                "模型输出必须是 cards/skipped JSON 对象", model_calls=calls, raw_response=raw
            )
        return body


def _prompt_groups(sources, cards, *, config: MemoryExtractionConfig | None = None):
    """Retain every source; fragment long source text using explicit character widths."""
    config = config or MemoryExtractionConfig()
    groups, current = [], []
    for source in sources:
        texts = [source["user_text"], *(m["text"] for m in source["assistant"]),
                 *(t["result"] for t in source["tools"])]
        if any(len(text) > config.fragment_max_chars for text in texts):
            if current:
                groups.append(current)
                current = []
            groups.extend([fragment] for fragment in _source_fragments(source, config))
        else:
            current.append(source)
    if current:
        groups.append(current)
    return groups, cards


def _source_fragments(source, config: MemoryExtractionConfig):
    """Keep source identities and every character, with overlap at boundaries."""
    entries = [("user", source, "user_text")]
    entries.extend(("assistant", message, "text") for message in source["assistant"])
    entries.extend(("tools", tool, "result") for tool in source["tools"])
    fragments = []
    for kind, original, field in entries:
        text, offset = original[field], 0
        while offset < len(text):
            width = min(len(text) - offset, config.fragment_max_chars)
            base = {key: source[key] for key in ("turn_id", "session_id", "user_message_id",
                                                "occurred_at", "turn_ref", "session_ref")}
            base.update(user_text="", assistant=[], tools=[])
            piece = text[offset:offset + width]
            if kind == "user":
                base.update(user_text=piece, offset=offset, total=len(text))
            else:
                base["context_user"] = source["user_text"][:config.context_user_chars]
                base[kind] = [{**original, field: piece, "offset": offset, "total": len(text)}]
            fragments.append(base)
            if offset + width == len(text):
                break
            overlap = min(config.fragment_overlap_cap, width // config.fragment_overlap_divisor, max(0, width - 1))
            offset += width - overlap
    return fragments


def _existing_card_views(store, scope, user_texts, *, config=None, retrieval_config=None):
    config = config or MemoryExtractionConfig()
    """只向提取器提供同身份的少量相关旧卡，真实 ID 不进入模型输入。"""
    from .memory_bm25 import MemoryBM25

    cards = []
    while len(cards) < config.card_scan_limit:
        page = store.search(scope, "", limit=min(config.card_page_size, config.card_scan_limit - len(cards)), offset=len(cards))
        cards.extend(page)
        if not page:
            break
    query = "\n".join(user_texts)
    ranked = MemoryBM25(config=retrieval_config).rank(cards, query)
    selected = [card for card, _ in ranked[:config.related_card_limit]]
    for card in cards:
        if (
            card.kind in _STABLE_KINDS
            and card not in selected
            and len(selected) < config.related_card_limit
        ):
            selected.append(card)
    return [
        dict(
            card_id=card.card_id,
            card_ref=f"C{index}",
            revision=card.revision,
            kind=card.kind.value,
            slot_key=card.slot_key,
            payload=card.payload,
        )
        for index, card in enumerate(selected, 1)
    ]
