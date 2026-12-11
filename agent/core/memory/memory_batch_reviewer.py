"""程序核对当前请求可见片段；不要求模型复述真实 ID 或逐字引文。"""
from __future__ import annotations
import json
import re
from agent.types.memory.claim_evidence import MemoryEvidenceConfig
from agent.types.memory.extraction import MemoryReviewResult, MemoryValidationResult
from agent.types.memory.categories import UserCardKind
from agent.types.memory.scope import scope_of
from .memory_validator import MemoryValidator
from .experience_rendering import experience_content
from .memory_claim_evidence import (
    has_source_overlap,
    unsupported_anchors,
    explicit_source_exclusion,
    unconfirmed_capability_only,
)


class MemoryBatchReviewer:
    def __init__(
        self, extractor, *, validator=None, evidence_config=None
    ):
        self.evidence_config = evidence_config or MemoryEvidenceConfig()
        self._extractor, self._validator = extractor, validator or MemoryValidator()

    def review_batch(self, turns, sessions):
        batch = self._extractor.extract_batch(turns, sessions)
        users = {
            m.message_id: m
            for turn, session in zip(turns, sessions)
            for m in session.messages
            if m.message_id == turn.user_message_id
            and m.role == "user"
            and m.source_type != "system_injected"
        }
        tools = {
            t.tool_call_id: t
            for turn, session in zip(turns, sessions)
            for t in session.tool_calls
            if t.turn_id == turn.turn_id
            and not t.tool_name.startswith("memory_")
        }
        candidates = []
        for proposal in batch.proposals:
            codes = []
            for ref in proposal.source_refs:
                raw = (
                    users[ref.source_id].content_text
                    if ref.source_type == "message" and ref.source_id in users
                    else (
                        tools[ref.source_id].text
                        or tools[ref.source_id].error_text
                        or ""
                        if ref.source_type == "tool_call" and ref.source_id in tools
                        else None
                    )
                )
                if raw is None:
                    codes.append("untrusted_source")
                    continue
                parts = []
                for span in proposal.source_fragments:
                    if (
                        span["source_type"] != ref.source_type
                        or span["source_id"] != ref.source_id
                    ):
                        continue
                    source = (
                        json.dumps(
                            dict(tools[ref.source_id].arguments_json or {}),
                            ensure_ascii=False,
                            sort_keys=True,
                        )
                        if span.get("source_field") == "arguments"
                        and ref.source_id in tools
                        else raw
                    )
                    offset, length = span["offset"], span["length"]
                    if offset < 0 or length < 0 or offset + length > len(source):
                        codes.append("invalid_source_span")
                        continue
                    parts.append(source[offset : offset + length])
                if not parts or "\n".join(
                    dict.fromkeys(parts)
                ) != proposal.source_texts.get(ref.source_id):
                    codes.append("source_not_visible")
            support = "\n".join(
                (*proposal.source_texts.values(), proposal.support_text)
            )
            text = (
                experience_content(proposal.payload)
                if proposal.kind is UserCardKind.REUSABLE_EXPERIENCE
                and all(
                    k in proposal.payload
                    for k in ("applicability", "action", "outcome", "limitations")
                )
                else proposal.payload.get("content", "")
            )
            if not has_source_overlap(text, support, config=self.evidence_config):
                codes.append("claim_without_source_overlap")
            if any(
                re.fullmatch(r"\d+(?:\.\d+)*", word)
                for word in unsupported_anchors(text, support, config=self.evidence_config)
            ):
                codes.append("unsupported_numeric_claim")
            if proposal.kind.value in (
                "profile",
                "stable_preference",
            ) and explicit_source_exclusion(support, config=self.evidence_config):
                codes.append("explicit_source_exclusion")
            if proposal.kind.value == "ongoing_fact" and unconfirmed_capability_only(
                support
            , config=self.evidence_config):
                codes.append("unconfirmed_capability_only")
            validation = (
                MemoryValidationResult(
                    proposal_id=proposal.proposal_id,
                    accepted=False,
                    validation_codes=tuple(codes),
                )
                if codes
                else self._validator.validate(proposal, scope=scope_of(sessions[-1]))
            )
            candidates.append(proposal.model_copy(update=dict(accepted=validation.accepted,
                validation_codes=validation.validation_codes, user_item=validation.user_item)))
        return MemoryReviewResult(
            candidates=tuple(candidates),
            extraction_issues=batch.issues,
            skipped=batch.skipped,
            model_calls=batch.model_calls,
        )
