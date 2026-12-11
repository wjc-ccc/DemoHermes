"""
MessageBus — 进程内消息总线（入站/出站双队列）

数据流向：
    Channel --publish_inbound--> [inbound]  --Gateway dispatch 消费-->
    [outbound] --publish_outbound--> Channel.deliver_to_OutboundEvent

这不是独立进程的 message bus，而是同进程 queue.Queue 的封装：
    - 各 Channel 只 put，不碰 Session/Loop
    - Gateway 是唯一消费者/生产者枢纽
    - 要分布式时把内部 Queue 换成 Redis List 即可，接口不变

None 是结束信号（sentinel）：close() 后消费者收到 None 退出。
"""
from __future__ import annotations

import queue
from typing import Generic, TypeVar

from agent.types.channel import InboundEvent, OutboundReply

T = TypeVar("T")


class _BusQueue(Generic[T]):
    """单条队列：put / get / 结束信号 / 长度观测。"""

    def __init__(self, name: str, maxsize: int = 0):
        self.name = name
        self._q: queue.Queue[T | None] = queue.Queue(maxsize=maxsize)

    def put(self, item: T) -> None:
        self._q.put(item)

    def get(self, timeout: float | None = None) -> T | None:
        """timeout 到期抛 queue.Empty；收到 None 表示总线已关闭。"""
        return self._q.get(block=True, timeout=timeout)

    def put_sentinel(self) -> None:
        """结束信号，消费线程收到 None 后退出。"""
        # Shutdown must not wait for a consumer that has already stopped.
        # The control marker is exempt from the configured work-queue capacity.
        with self._q.mutex:
            self._q.queue.append(None)
            self._q.unfinished_tasks += 1
            self._q.not_empty.notify()

    def qsize(self) -> int:
        return self._q.qsize()

## gateway和channel 传递信息 这时候已经转为唯一字段进行传递
class MessageBus:
    """一对入站/出站队列，Gateway 与 Channel 之间的唯一传送带。"""

    def __init__(self, maxsize: int = 0):
        self._inbound: _BusQueue[InboundEvent] = _BusQueue("inbound", maxsize=maxsize)
        self._outbound: _BusQueue[OutboundReply] = _BusQueue("outbound", maxsize=maxsize)

    # ---- 输入侧：Channel → Gateway ----
    def publish_inbound(self, event: InboundEvent) -> None:
        self._inbound.put(event)

    def next_inbound(self, timeout: float | None = None) -> InboundEvent | None:
        return self._inbound.get(timeout=timeout)

    # ---- 输出侧：Gateway → Channel ----
    def publish_outbound(self, reply: OutboundReply) -> None:
        self._outbound.put(reply)

    def next_outbound(self, timeout: float | None = None) -> OutboundReply | None:
        return self._outbound.get(timeout=timeout)

    # ---- 观测与生命周期 ----
    @property
    def inbound_size(self) -> int:
        return self._inbound.qsize()

    @property
    def outbound_size(self) -> int:
        return self._outbound.qsize()

    def close_inbound(self) -> None:
        """停止新入站。已在队列中的事件仍会被取走，结束信号排在它们后面。"""
        self._inbound.put_sentinel()

    def close_outbound(self) -> None:
        """排空已发布的回复后让出站线程退出。"""
        self._outbound.put_sentinel()

    def close(self) -> None:
        """双侧发结束信号，消费线程收到 None 后自行退出。"""
        self.close_inbound()
        self.close_outbound()
