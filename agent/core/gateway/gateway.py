"""
Gateway — 进程内消息枢纽（MessageBus 双队列 + 按 session_key 排队）

核心能力：
    1. Channel 注册与管理（register_channel / get_channel）
    2. MessageBus 输入输出（submit/ask 入站，_outbound_dispatch_loop 出站分发）
    3. session_key 构建与上下文寻找（build_session_key + SessionStore）
    4. 同 session_key 按到达顺序串行（每 key 一个待处理队列），不同 key 并行（线程池）

数据流：
    Channel.parse_to_InboundEvent(raw)
        → submit/ask → [inbound]
        → dispatch：build_session_key → 进该 key 的待处理队列
        → worker：Agent.run_turn
        → [outbound] → 按 source.channel 路由 → Channel.deliver_to_OutboundEvent

斜杠命令（/new /reset /help）在 Gateway 短路处理，不进入 Agent。
"""
from __future__ import annotations

import logging
import queue
import threading
import time
import uuid
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from functools import partial

from ..channel.baseChannel import BaseChannel
from agent.types.agent import AgentProtocol
from agent.core.event_bus import EventBus
from agent.types.events import LoopEvent
from agent.types.channel import InboundEvent, OutboundReply
from agent.types.gateway import GatewayConfig
from agent.types.prompt import PromptConfig
from .message_bus import MessageBus
from .session_key import build_session_key

logger = logging.getLogger(__name__)

# 同步 ask 的默认等待上限（秒）




class Gateway:
    def __init__(
        self,
        *,
        agent: AgentProtocol,
        event_bus: EventBus | None = None,
        workers: int | None = None,
        config: GatewayConfig | None = None,
        prompt_config: PromptConfig | None = None,
        bus: MessageBus | None = None,
    ):
        self.config = config or GatewayConfig()
        self.prompts = prompt_config or PromptConfig()
        self.agent = agent
        self.agent_id = agent.agent_id
        self.bus = bus if bus is not None else MessageBus(maxsize=self.config.queue_size)
        self.events = event_bus if event_bus is not None else EventBus()
        self._channels: dict[str, BaseChannel] = {}
        self._workers = self.config.workers if workers is None else workers
        self._executor = ThreadPoolExecutor(max_workers=self._workers, thread_name_prefix="gw-in")
        # key 在表中 = 该会话有任务正在执行；deque 里是按到达顺序排在它后面的任务
        self._pending: dict[str, deque[tuple]] = {}
        self._pending_guard = threading.Lock()
        self._closed = False
        self._threads: list[threading.Thread] = []
        self._running = False
        self._reply_waiters: dict[str, Future] = {}
        self._waiter_lock = threading.Lock()
        self._outstanding = 0
        self._plans = 0
        self._stopping = False
        self._idle = threading.Condition(self._pending_guard)

    # ================= Channel 注册 =================
    def register_channel(self, channel: BaseChannel) -> None:
        """注册 Channel 并回绑 Gateway（Channel.send_gateway 才有去处）。"""
        self._channels[channel.name] = channel
        channel.bind_gateway(self)
        logger.info("注册 channel=%s", channel.name)

    def unregister_channel(self, name: str) -> None:
        channel = self._channels.pop(name, None)
        if channel is not None:
            channel.unbind_gateway()

    def get_channel(self, name: str) -> BaseChannel | None:
        return self._channels.get(name)

    # ================= 生命周期 =================
    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._threads = [
            threading.Thread(target=self._inbound_dispatch_loop, name="gw-in-dispatch", daemon=True),
            threading.Thread(target=self._outbound_dispatch_loop, name="gw-out-dispatch", daemon=True),
        ]
        for t in self._threads:
            t.start()
        logger.info("gateway 已启动 workers=%s channels=%s", self._workers, list(self._channels))

    def stop(self) -> None:
        """停止新入站，等已接收的计划和轮次结束后再排空出站并关闭渠道。"""
        if self._closed:
            return
        self._stopping = True
        self._running = False
        self.bus.close_inbound()
        for thread in self._threads:
            if thread.name == "gw-in-dispatch" and thread is not threading.current_thread():
                thread.join(timeout=self.config.shutdown_timeout)
        self._wait_idle()
        self.bus.close_outbound()
        for thread in self._threads:
            if thread.name == "gw-out-dispatch" and thread is not threading.current_thread():
                thread.join(timeout=self.config.shutdown_timeout)
        for name, channel in list(self._channels.items()):
            try:
                channel.stop()
            except Exception:
                logger.exception("停止 channel=%s 失败", name)
        self._closed = True
        self._executor.shutdown(wait=True)
        logger.info("gateway 已停止")

    def _wait_idle(self) -> None:
        """计划收尾期间轮次池仍可接收该计划的下一段和已排队的普通消息。"""
        with self._pending_guard:
            while self._pending or self._outstanding or self._plans:
                self._idle.wait()

    # ================= 入站入口 =================
    def submit(self, event: InboundEvent) -> None:
        """异步：解析好的 InboundEvent 入队，不等待回复。"""
        self.bus.publish_inbound(event)

    ### TODO：是否每个Channel应该自己判断是否等待完整返回 而不是Gateway提供不同的处理办法呢？
    def ask(self, event: InboundEvent, *, timeout: float | None = None) -> OutboundReply:
        """
        同步问一句：仍走完整 MessageBus 链路，
        用 correlation_id 在出站侧唤醒等待者（HTTP / CLI 同步场景用）。
        """
        corr = uuid.uuid4().hex
        event = event.model_copy(update={"metadata": {**event.metadata, "correlation_id": corr}})
        waiter: Future = Future()
        with self._waiter_lock:
            self._reply_waiters[corr] = waiter
        self.submit(event)
        try:
            return waiter.result(timeout=self.config.ask_timeout if timeout is None else timeout)
        except FutureTimeoutError:
            return OutboundReply(
                text="", source=event.source, metadata={"error": "等待 Agent 回复超时"},
            )
        finally:
            with self._waiter_lock:
                self._reply_waiters.pop(corr, None)

    # ================= 线程task1：入站调度 =================
    def _inbound_dispatch_loop(self) -> None:
        """持续从 inbound 取事件，按 session_key 进各自的待处理队列。结束信号之前的事件都会入队。"""
        while True:
            try:
                event = self.bus.next_inbound(timeout=self.config.poll_interval)
            except queue.Empty:
                continue
            if event is None:
                break
            key = build_session_key(event.source, agent_id=self.agent_id)
            self._schedule(key, partial(self._process_inbound, key, event))

    # ================= 核心：按 session_key 排队 =================
    def _schedule(self, session_key: str, job) -> Future:
        """同 key 按到达顺序串行；排队的任务不占 worker，空闲 key 才提交线程池。"""
        future: Future = Future()
        with self._pending_guard:
            waiting = self._pending.get(session_key)
            if waiting is not None:
                waiting.append((job, future))
                return future
            self._pending[session_key] = deque()
            self._outstanding += 1
        self._submit(session_key, job, future)
        return future

    def _submit(self, session_key: str, job, future: Future) -> None:
        try:
            self._executor.submit(self._run_job, session_key, job, future)
        except RuntimeError as exc:  # 线程池已 shutdown
            with self._pending_guard:
                self._outstanding -= 1
                dropped = [future, *(item for _, item in self._pending.pop(session_key, ()))]
                if not self._pending and self._outstanding == 0 and self._plans == 0:
                    self._idle.notify_all()
            for item in dropped:
                item.set_exception(exc)

    def _run_job(self, session_key: str, job, future: Future) -> None:
        try:
            if self._closed:
                raise RuntimeError("gateway 已停止")
            future.set_result(job())
        except Exception as exc:
            future.set_exception(exc)
        finally:
            with self._pending_guard:
                waiting = self._pending[session_key]
                following = waiting.popleft() if waiting else None
                if following is None:
                    del self._pending[session_key]
                self._outstanding -= 1
                if following is not None:
                    self._outstanding += 1
                if not self._pending and self._outstanding == 0 and self._plans == 0:
                    self._idle.notify_all()
            if following is not None:
                self._submit(session_key, *following)

    # ACTION-HOOK-10：显式计划入口在 Loop 外调度；每段复用正常持久化 turn。
    # 关闭 action 时拒绝计划任务，不隐式改变普通对话模式。
    ## /plan模式吗？
    def create_plan(self, plan, source):
        return self.agent.create_plan(plan, source)

    def run_plan(self, plan_id: str, source):
        with self._pending_guard:
            if self._stopping or self._closed:
                raise RuntimeError("gateway 已停止")
            self._plans += 1
        key = build_session_key(source, agent_id=self.agent_id)
        try:
            return self.agent.run_plan(
                plan_id, source, enqueue_turn=lambda job: self._schedule(key, job),
            )
        finally:
            with self._pending_guard:
                self._plans -= 1
                if not self._pending and self._outstanding == 0 and self._plans == 0:
                    self._idle.notify_all()

    # ================= 核心：处理入站事件 =================
    def _process_inbound(self, session_key: str, event: InboundEvent) -> None:
        try:
            reply = self._handle(session_key, event)
        except Exception as exc:
            logger.exception("处理入站事件失败 key=%s", session_key)
            reply = self._reply(event, self.config.failure_text, session_key=session_key, error=str(exc))
        self.bus.publish_outbound(reply)

    def _handle(self, session_key: str, event: InboundEvent) -> OutboundReply:
        """斜杠命令在此短路，其余内容交给 Agent 跑一轮。"""
        text = (event.text or "").strip()
        if text in self.config.help_commands:
            return self._reply(event, self.config.help_text)
        if text in self.config.reset_commands:
            reset = self.agent.reset_session(session_key, event.source)
            return self._reply(event, f"已新开会话 session_id={reset.new_session.session_id}")
        result = self.agent.run_turn(session_key, event)
        metadata = dict(turn_id=result.turn_id, session_id=result.session_id, session_key=session_key)
        if result.error:
            metadata["error"] = result.error
        if result.persistence_error:
            metadata["persistence_error"] = result.persistence_error
        return self._reply(event, result.final_text or "", **metadata)

    @staticmethod
    def _reply(event: InboundEvent, text: str, **metadata) -> OutboundReply:
        return OutboundReply(
            text=text,
            source=event.source,
            metadata={"correlation_id": event.metadata.get("correlation_id"), **metadata},
        )

    # ================= 线程task2：出站分发 =================
    def _outbound_dispatch_loop(self) -> None:
        """从 outbound 取回复：先唤醒同步等待者，再按 source.channel 路由投递。"""
        while True:
            try:
                reply = self.bus.next_outbound(timeout=self.config.poll_interval)
            except queue.Empty:
                continue
            if reply is None:
                break

            corr = (reply.metadata or {}).get("correlation_id")
            if corr:
                with self._waiter_lock:
                    waiter = self._reply_waiters.pop(corr, None)
                if waiter is not None:
                    waiter.set_result(reply)

            if reply.text.strip() == self.prompts.silent_reply:
                continue
            ch = self._channels.get(reply.source.channel)
            if ch is None:
                logger.warning("出站找不到 channel=%s", reply.source.channel)
                continue
            try:
                ch.deliver_to_OutboundEvent(reply)
                ch.status["outbound_event_count"] += 1
                meta = reply.metadata or {}
                self.events.publish(
                    LoopEvent(
                        type="outbound_reply",
                        turn_id=str(meta.get("turn_id") or ""),
                        session_id=str(meta.get("session_id") or ""),
                        session_key=str(meta.get("session_key") or ""),
                        data={
                            "channel": reply.source.channel,
                            "text_preview": reply.text[:self.config.reply_preview_chars],
                            "error": meta.get("error"),
                        },
                    )
                )
            except Exception:
                ch.status["error_count"] += 1
                logger.exception("出站投递失败 channel=%s", reply.source.channel)

    # ================= 观测 =================
    def status(self) -> dict:
        """gateway 运行状态快照（/api/status 用）。"""
        description = self.agent.describe()
        with self._pending_guard:
            queued = sum(len(waiting) for waiting in self._pending.values())
            busy = len(self._pending)
        return {
            "agent_id": self.agent_id,
            "running": self._running,
            "channels": {
                name: ch.status for name, ch in self._channels.items()
            },
            "bus": {"inbound": self.bus.inbound_size, "outbound": self.bus.outbound_size},
            "turns": {"busy_sessions": busy, "queued": queued},
            "sessions": list(description.sessions),
            "memory_enabled": description.memory,
            "model": description.model,
            "tools": list(description.tools),
            "skills": list(description.skills),
        }
