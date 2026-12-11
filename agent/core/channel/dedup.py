"""
TTL 消息去重 — Hermes helpers.MessageDeduplicator 的精简移植

平台重推同一条消息（webhook 重试 / ws 重连重放）时防止 Agent 重复处理。
key 首次见到返回 False 并记录；TTL 内再次见到返回 True。

BaseChannel 持有一份，should_accept 默认按 message_id 调用；
ingest 在入队前去重，重放的带附件消息不会占线程池名额。
"""
from __future__ import annotations

from agent.types.channel import ChannelConfig
import threading
import time


class TTLDedup:
    """线程安全的 TTL 去重缓存（默认 300s / 1000 条上限）。"""

    def __init__(self, ttl: float | None = None, maxsize: int | None = None, *, config: ChannelConfig | None = None) -> None:
        self.config = config or ChannelConfig()
        self.ttl = self.config.dedup_ttl if ttl is None else ttl
        self.maxsize = self.config.dedup_size if maxsize is None else maxsize
        self._seen: dict[str, float] = {}
        self._lock = threading.Lock()

    def is_dup(self, key: str) -> bool:
        if not key:
            return False
        now = time.time()
        with self._lock:
            self._purge(now)
            if key in self._seen:
                return True
            self._seen[key] = now
            if len(self._seen) > self.maxsize:
                # 超上限：淘汰最旧的一批（保留最近 80%）
                for old in sorted(self._seen, key=self._seen.get)[: max(1, self.maxsize // self.config.dedup_eviction_divisor)]:
                    self._seen.pop(old, None)
            return False

    def _purge(self, now: float) -> None:
        expired = [k for k, ts in self._seen.items() if now - ts > self.ttl]
        for k in expired:
            self._seen.pop(k, None)
