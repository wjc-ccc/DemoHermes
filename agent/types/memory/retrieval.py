"""memory / retrieval 数据契约。"""
from __future__ import annotations
from dataclasses import dataclass


@dataclass(frozen=True)
class MemorySearchHit:
    reference: str
    source: str  # 来源类别：卡片、对话历史或原文。
    title: str
    snippet: str
    matched_keywords: tuple[str, ...]
    evidence_refs: tuple[str, ...]
    score: float
    created_at: float
    kind: str | None = None
    content: str | None = None  # 自动召回使用的有界正文。
    match_reason: str = ""
    card_id: str | None = None
    revision: int | None = None  # 卡片修订号，供 memory_edit 乐观锁使用。
    read_offset: int = 0  # 原文命中位置附近的字符偏移，可直接传给 memory_read。


@dataclass(frozen=True)
class MemoryReadPage:
    reference: str
    source: str
    content: str
    offset: int
    next_offset: int | None
    total_chars: int
    context: tuple[dict, ...] = ()
    card_revision: int | None = None  # 读取时绑定的版本，只供实际曝光记账使用。


from dataclasses import dataclass
from pydantic import Field, model_validator
from agent.types.config import PolicyConfig, PositiveInt, PositiveFloat, NonNegativeInt


class MemoryRetrievalConfig(PolicyConfig):
    generic_terms: frozenset[str] = frozenset(
        {
            "help",
            "work",
            "problem",
            "question",
            "thing",
            "user",
            "memory",
            "帮助",
            "工作",
            "问题",
            "事情",
            "用户",
            "记忆",
            "内容",
            "以前",
            "怎么",
            "如何",
        }
    )
    stop_terms: frozenset[str] = frozenset(("项目", "之前", "请问", "一下", "怎么", "如何", "进行", "处理"))
    non_ascii_min_chars: PositiveInt = 2
    specific_ascii_min_chars: PositiveInt = 3
    tokenizer_hmm: bool = False
    query_chars: PositiveInt = 512
    search_limit: PositiveInt = 10
    max_search_limit: PositiveInt = 50
    read_limit: PositiveInt = 2000
    max_read_limit: PositiveInt = 4000
    source_message_limit: PositiveInt = 50
    reference_chars: PositiveInt = 256
    title_chars: PositiveInt = 40
    snippet_chars: PositiveInt = 260
    snippet_leading_chars: NonNegativeInt = 60
    neighbor_snippet_chars: PositiveInt = 200
    read_leading_chars: NonNegativeInt = 120
    read_leading_divisor: PositiveInt = 4
    exact_match_score: PositiveFloat = 1_000_000.0
    history_match_weight: PositiveFloat = 2.0
    bm25_cache_size: PositiveInt = 8
    bm25_keyword_weight: PositiveFloat = 2.0
    bm25_body_weight: PositiveFloat = 1.0
    result_title_chars: PositiveInt = 120
    keyword_chars: PositiveInt = 80
    keyword_limit: PositiveInt = 8
    evidence_ref_chars: PositiveInt = 160
    evidence_ref_limit: PositiveInt = 5
