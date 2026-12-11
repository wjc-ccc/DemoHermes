"""只检查真实使用的卡片结构、敏感信息和预算。"""
from __future__ import annotations
from agent.types.memory.validation import MemoryValidationConfig
import re
import unicodedata
import uuid
from agent.types.memory.items import UserMemoryItem
from agent.types.memory.categories import UserCardKind
from agent.types.memory.scope import is_personal_scope
from agent.types.memory.extraction import MemoryValidationResult
from .experience_rendering import experience_content


# 用户卡片只描述用户本人；同事、家人等第三方的身份与习惯不入卡。



def _normalized_keywords(keywords: tuple[str, ...], *, config=None) -> tuple[str, ...]:
    config = config or MemoryValidationConfig()
    unique = {}
    for raw in keywords:
        value = unicodedata.normalize("NFKC", raw).strip()
        key = value.casefold()
        if value and key not in config.generic_keywords:
            unique.setdefault(key, value)
    return tuple(unique.values())


def experience_keywords_valid(keywords: tuple[str, ...], *, config=None) -> bool:
    config = config or MemoryValidationConfig()
    normalized = _normalized_keywords(keywords, config=config)
    unique = {value.casefold() for value in normalized if value}
    return (
        1 <= len(normalized) <= config.max_keywords
        and len(unique) == len(normalized)
        and all(
            len(value) <= config.keyword_chars and value.casefold() not in config.generic_keywords
            for value in normalized
        )
    )


class MemoryValidator:
    version = "memory-validator-v6"

    def __init__(self, *, id_factory=None, config=None):
        self.config = config or MemoryValidationConfig()
        self._id_factory = id_factory or (lambda: str(uuid.uuid4()))


    def validate(self, proposal, *, scope):
        config = self.config
        codes = []
        text = (
            experience_content(proposal.payload)
            if proposal.kind is UserCardKind.REUSABLE_EXPERIENCE
            and all(
                k in proposal.payload
                for k in ("applicability", "action", "outcome", "limitations")
            )
            else proposal.payload.get("content", "")
        )
        if not proposal.source_refs:
            codes.append("missing_evidence")
        if not is_personal_scope(scope):
            codes.append("missing_user_scope")
        if any(
            pattern.search("\n".join((text, *proposal.keywords)))
            for pattern in config.sensitive_patterns
        ):
            codes.append("sensitive_content")
        if (
            len(text)
            > (config.experience_chars if proposal.kind is UserCardKind.REUSABLE_EXPERIENCE else config.fact_chars)
        ):
            codes.append("card_claim_too_long")
        if (
            proposal.kind is UserCardKind.REUSABLE_EXPERIENCE
            and not experience_keywords_valid(proposal.keywords, config=config)
        ):
            codes.append("invalid_experience_keywords")
        if (
            proposal.kind in config.card_subjects
            and proposal.slot_key.split(":", 2)[1] not in config.card_subjects[proposal.kind]
        ):
            codes.append("third_party_subject")
        item = None
        if not codes:
            try:
                item = UserMemoryItem(
                    card_id=self._id_factory(),
                    scope_key=scope.storage_key,
                    kind=proposal.kind,
                    slot_key=proposal.slot_key,
                    payload=proposal.payload,
                    keywords=_normalized_keywords(proposal.keywords, config=config),
                    source_refs=proposal.source_refs,
                )
            except ValueError:
                codes.append("invalid_card_payload")
        return MemoryValidationResult(
            proposal_id=proposal.proposal_id,
            accepted=not codes,
            validation_codes=tuple(codes),
            user_item=item,
        )
