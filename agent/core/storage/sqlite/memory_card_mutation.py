"""显式更正和删除随轮次事务提交；不接收显示字段或来源权限。"""
from __future__ import annotations
import re
from agent.types.memory.claim_evidence import MemoryEvidenceConfig
from agent.types.memory.categories import UserCardStatus
from agent.types.memory.items import CardSourceRefItem
from agent.types.memory.extraction import MemoryProposal
from agent.core.memory.memory_validator import MemoryValidator
from agent.core.memory.experience_rendering import card_text, experience_content
from agent.core.memory.memory_claim_evidence import (
    has_source_overlap,
    unsupported_anchors,
)
from .memory_store import read_user_memory, put_user_memory
from .errors import IntegrityError, RevisionConflictError


class MemoryCardConflictError(ValueError):
    pass


class SqliteMemoryCardMutationService:
    def __init__(self, database, *, validator=None, evidence_config=None):
        self.evidence_config = evidence_config or MemoryEvidenceConfig()
        self.db, self._validator = database, validator or MemoryValidator()

    def apply(self, conn, scope, source_message_id, payload):
        item = read_user_memory(conn, payload.card_id, scope_key=scope.storage_key)
        if item is None:
            raise LookupError(payload.card_id)
        if item.revision != payload.expected_revision:
            raise RevisionConflictError("卡片正文已改变")
        if item.status not in (UserCardStatus.ACTIVE, UserCardStatus.DISABLED):
            raise MemoryCardConflictError("卡片已被替代或删除")
        source = conn.execute(
            "SELECT m.content_text FROM messages m JOIN sessions s USING(session_id) WHERE m.message_id=? AND m.role='user' AND s.scope_key=?",
            (source_message_id, scope.storage_key),
        ).fetchone()
        if source is None:
            raise IntegrityError("更正来源不属于当前用户")
        ref = CardSourceRefItem(source_type="message", source_id=source_message_id)
        refs = tuple(
            {(r.source_type, r.source_id): r for r in (*item.source_refs, ref)}.values()
        )
        if payload.operation == "delete":
            return put_user_memory(
                conn,
                item.model_copy(
                    update={"status": UserCardStatus.DELETED, "source_refs": refs}
                ),
                expected_revision=item.revision,
            )
        if not payload.payload:
            raise ValueError("更正缺少正文")
        if item.kind.value != "reusable_experience" and any(
            payload.payload.get(k) != item.payload[k] for k in ("subject", "attribute")
        ):
            raise ValueError("不能改变事实归属或槽位")
        proposal = MemoryProposal(
            proposal_id="edit",
            kind=item.kind,
            payload=payload.payload,
            keywords=payload.keywords
            if payload.keywords is not None
            else item.keywords,
            source_refs=(ref,),
            source_texts={source_message_id: source[0]},
        )
        result = self._validator.validate(proposal, scope=scope)
        if not result.accepted:
            raise ValueError(",".join(result.validation_codes))
        text = card_text(result.user_item)
        support = source[0] + "\n" + card_text(item)
        if not has_source_overlap(text, support, config=self.evidence_config) or any(
            re.fullmatch(r"\d+(?:\.\d+)*", value)
            for value in unsupported_anchors(text, support, config=self.evidence_config)
        ):
            raise ValueError("更正缺少用户来源支持")
        return put_user_memory(
            conn,
            item.model_copy(
                update={
                    "payload": result.user_item.payload,
                    "keywords": result.user_item.keywords,
                    "source_refs": refs,
                }
            ),
            expected_revision=item.revision,
        )
