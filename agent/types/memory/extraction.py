"""模型只提语义，程序绑定实际可见来源。"""
from __future__ import annotations
from pydantic import BaseModel, ConfigDict, Field
from agent.types.memory.categories import UserCardKind, ExperienceOutcome
from agent.types.memory.items import UserMemoryItem, CardSourceRefItem, make_slot_key
from agent.types.perception.trace import ModelCallSnapshot


class MemoryCardDraftItem(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: UserCardKind
    source_turn_refs: tuple[str, ...] = Field(min_length=1)
    update_card_ref: str | None = None
    subject: str | None = None
    attribute: str | None = None
    content: str | None = None
    keywords: tuple[str, ...] = ()
    applicability: str | None = None
    action: str | None = None
    outcome: str | None = None
    limitations: str | None = None
    outcome_status: ExperienceOutcome | None = None


class MemoryProposal(BaseModel):
    """来源片段和原文只在本次校验中使用，不复制到卡片。"""

    model_config = ConfigDict(frozen=True, extra="forbid")
    proposal_id: str
    kind: UserCardKind
    payload: dict[str, str]
    keywords: tuple[str, ...] = ()
    source_refs: tuple[CardSourceRefItem, ...]
    source_turn_refs: tuple[str, ...] = ()
    source_fragments: tuple[dict, ...] = ()
    source_texts: dict[str, str] = Field(default_factory=dict)
    update_target: dict | None = None
    support_text: str = ""
    accepted: bool | None = None
    validation_codes: tuple[str, ...] = ()
    user_item: UserMemoryItem | None = None

    @property
    def slot_key(self):
        return (
            None
            if self.kind is UserCardKind.REUSABLE_EXPERIENCE
            else make_slot_key(
                self.kind, self.payload["subject"], self.payload["attribute"]
            )
        )


class MemoryValidationResult(BaseModel):
    model_config = ConfigDict(frozen=True)
    proposal_id: str
    accepted: bool
    validation_codes: tuple[str, ...] = ()
    user_item: UserMemoryItem | None = None


class MemoryExtractionIssue(BaseModel):
    model_config = ConfigDict(frozen=True)
    proposal_id: str
    code: str
    detail: str | None = None


class MemorySkipDraftItem(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    source_turn_refs: tuple[str, ...] = Field(min_length=1)
    reason: str = Field(min_length=1, max_length=500)


class MemorySkip(BaseModel):
    model_config = ConfigDict(frozen=True)
    source_refs: tuple[CardSourceRefItem, ...] = ()
    source_turn_refs: tuple[str, ...] = ()
    reason: str


class MemoryExtractionBatch(BaseModel):
    model_config = ConfigDict(frozen=True)
    proposals: tuple[MemoryProposal, ...] = ()
    issues: tuple[MemoryExtractionIssue, ...] = ()
    skipped: tuple[MemorySkip, ...] = ()
    model_calls: tuple[ModelCallSnapshot, ...] = ()


class MemoryReviewResult(BaseModel):
    model_config = ConfigDict(frozen=True)
    candidates: tuple[MemoryProposal, ...]
    extraction_issues: tuple[MemoryExtractionIssue, ...] = ()
    skipped: tuple[MemorySkip, ...] = ()
    model_calls: tuple[ModelCallSnapshot, ...] = ()


MEMORY_EXTRACTOR_VERSION = "memory-extractor-v18"
