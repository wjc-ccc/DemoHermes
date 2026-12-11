"""按运行时 scope 检索卡片、对话原文、工具结果和已登记文档。

职责：提供关键词搜索、按引用分页读取，以及少量经验卡的自动召回。
边界：只读；当前没有语义/RAG 检索，卡片写入与失效由存储层管理。
关联：memory_search/read 工具调用这里；MemoryContextLoader 调用 recall。
每次读取重新校验 scope，不能依赖模型传来的引用自行授权。
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Iterable

from agent.types.memory.items import UserMemoryItem, make_slot_key
from agent.types.memory.categories import UserCardKind
from agent.types.memory.scope import IdentityScope
from agent.types.memory.layers import MemoryLayer

from agent.types.memory.retrieval import MemoryReadPage, MemorySearchHit




def _normal(text: str) -> str:
    return " ".join(text.casefold().split())


def _terms(query: str, *, unique: bool = True, config=None) -> tuple[str, ...]:
    """使用成熟中文分词，英文标识符与路径保留完整。"""
    from agent.types.memory.retrieval import MemoryRetrievalConfig
    config = config or MemoryRetrievalConfig()
    import jieba
    import unicodedata

    tokens = []
    normalized = unicodedata.normalize("NFKC", query).casefold().replace("\\", "/")
    for part in re.split(r"([a-z]:/[a-z0-9_./+#-]+|[a-z0-9_./+#-]+)", normalized):
        if not part:
            continue
        pieces = (
            [part]
            if re.fullmatch(r"(?:[a-z]:/)?[a-z0-9_./+#-]+", part)
            else jieba.lcut_for_search(part, HMM=config.tokenizer_hmm)
        )
        for value in pieces:
            value = value.strip()
            if (
                not value
                or not any(ch.isalnum() for ch in value)
                or value in config.generic_terms
                or value in config.stop_terms
            ):
                continue
            if not value.isascii() and len(value) < config.non_ascii_min_chars:
                continue
            tokens.append(value)
    return tuple(dict.fromkeys(tokens)) if unique else tuple(tokens)


def _contains(text: str, token: str) -> bool:
    haystack, needle = _normal(text), _normal(token)
    if not needle:
        return False
    if needle.isascii() and needle[0].isalnum() and needle[-1].isalnum():
        return (
            re.search(
                r"(?<![a-z0-9_])" + re.escape(needle) + r"(?![a-z0-9_])", haystack
            )
            is not None
        )
    return needle in haystack


def _specific_keyword(value: str, *, config=None) -> bool:
    from agent.types.memory.retrieval import MemoryRetrievalConfig
    config = config or MemoryRetrievalConfig()
    keyword = _normal(value)
    return keyword not in config.generic_terms and len(keyword) >= (config.specific_ascii_min_chars if keyword.isascii() else config.non_ascii_min_chars)


def _entity_match(item: UserMemoryItem, query: str) -> bool:
    """只提升明确项目名的精确命中，不把项目名相似当作同一项目。"""
    identity = item.payload.get("subject")
    if not identity or identity in {"user", "assistant"}:
        return False
    normalize = lambda text: make_slot_key(
        UserCardKind.ONGOING_FACT, text, "entity"
    ).split(":", 2)[1]
    mentions = re.findall(r"[【「]([^】」]+)[】」]", query)
    return any(
        normalize(name) == normalize(identity) for name in mentions
    ) or _contains(query, identity)


def _timestamp(value: datetime | None) -> float:
    return value.timestamp() if value is not None else 0.0


def _excerpt(value: str, terms: tuple[str, ...], *, limit: int | None = None, leading_chars: int | None = None) -> str:
    from agent.types.memory.retrieval import MemoryRetrievalConfig
    config = MemoryRetrievalConfig()
    limit = config.snippet_chars if limit is None else limit
    leading_chars = config.snippet_leading_chars if leading_chars is None else leading_chars
    text = " ".join(value.split())
    if len(text) <= limit:
        return text
    positions = [text.casefold().find(term) for term in terms]
    positions = [position for position in positions if position >= 0]
    start = max(0, min(positions) - leading_chars) if positions else 0
    end = min(len(text), start + limit)
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")


def _allowed_document_scopes(scope: IdentityScope) -> tuple[tuple[str, str], ...]:
    return (
        ("user", scope.storage_key),
        (
            "project",
            IdentityScope(
                organization_id=scope.organization_id,
                tenant_id=scope.tenant_id,
                project_id=scope.project_id,
            ).storage_key,
        ),
        ("policy", IdentityScope(organization_id=scope.organization_id).storage_key),
    )


def _evidence_refs(item: UserMemoryItem) -> tuple[str, ...]:
    from .experience_rendering import card_references

    return card_references(item)
