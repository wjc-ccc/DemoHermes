"""分词后的卡片在内存 FTS5 中评分，不建立持久化搜索表。"""
from __future__ import annotations
from collections import OrderedDict
from agent.types.memory.retrieval import MemoryRetrievalConfig
import sqlite3
import threading
from .retrieval_terms import _terms, _entity_match
from .experience_rendering import card_text


class MemoryBM25:
    def __init__(self, *, config: MemoryRetrievalConfig | None = None):
        self.config = config or MemoryRetrievalConfig()
        self._cache = OrderedDict()
        self._lock = threading.RLock()

    def _encoded(self, text):
        return [
            "t" + value.encode("utf-8").hex() for value in _terms(text, unique=False, config=self.config)
        ]

    def rank(self, cards, query):
        if not cards:
            return []
        scopes = {card.scope_key for card in cards}
        if len(scopes) != 1:
            raise ValueError("检索索引不能混合身份")
        tokens = self._encoded(query)
        if not tokens:
            return []
        key = (
            next(iter(scopes)),
            tuple(
                (c.card_id, tuple(sorted(c.payload.items())), tuple(c.keywords))
                for c in cards
            ),
        )
        with self._lock:
            conn = self._cache.get(key)
            if conn is None:
                conn = sqlite3.connect(":memory:", check_same_thread=False)
                conn.execute(
                    "CREATE VIRTUAL TABLE cards USING fts5(identity UNINDEXED,keywords,body)"
                )
                conn.executemany(
                    "INSERT INTO cards(identity,keywords,body) VALUES (?,?,?)",
                    (
                        (
                            c.card_id,
                            " ".join(self._encoded(" ".join(c.keywords))),
                            " ".join(self._encoded(" ".join(c.payload.values()))),
                        )
                        for c in cards
                    ),
                )
                self._cache[key] = conn
                if len(self._cache) > self.config.bm25_cache_size:
                    self._cache.popitem(last=False)[1].close()
            self._cache.move_to_end(key)
            match = " OR ".join('"' + token + '"' for token in dict.fromkeys(tokens))
            values = dict(
                conn.execute(
                    "SELECT identity,-bm25(cards,0,?,?) FROM cards WHERE cards MATCH ?",
                    (self.config.bm25_keyword_weight, self.config.bm25_body_weight, match),
                )
            )
        requested = {c.payload.get("subject") for c in cards if _entity_match(c, query)}
        found = [
            (card, values[card.card_id])
            for card in cards
            if card.card_id in values
            and (
                not requested
                or not card.payload.get("subject")
                or card.payload.get("subject") in requested
                or card.payload.get("subject") in {"user", "assistant"}
            )
        ]
        return sorted(
            found,
            key=lambda row: (not _entity_match(row[0], query), -row[1], row[0].card_id),
        )


_INDEX = MemoryBM25()


def bm25_cards(cards, query):
    return _INDEX.rank(tuple(cards), query)
