"""
CronScheduler — 到点后用登记时的会话来源提交一轮新会话

每次触发复制原 SessionSource，只换唯一 thread_id、清空 reply_to_message_id：
    session_key 带上新 thread → 新会话，没有历史
    build_memory_scope 不看 thread → 仍归原用户
    出站按 source.channel → 回到原 channel
Gateway 不识别定时任务或邮件，只看到普通 InboundEvent。
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from pathlib import Path
from typing import Callable

from agent.core.gateway.session_key import parse_session_key
from agent.types.prompt import PromptConfig
from agent.types.channel import InboundEvent, SessionSource
from .jobs import CronJob, JobStore

logger = logging.getLogger(__name__)

from agent.types.cron import CronConfig


class CronScheduler:
    def __init__(self, gateway, jobs: JobStore, *, fetch_mail: Callable[[Path], list | None] | None = None,
                 interval: float | None = None, clock=time.time, config: CronConfig | None = None, prompt_config: PromptConfig | None = None) -> None:
        self.config = config or CronConfig()
        self.prompts = prompt_config or PromptConfig()
        self._gateway = gateway
        self._jobs = jobs
        self._fetch_mail = fetch_mail
        self._interval = self.config.interval if interval is None else interval
        self._clock = clock
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="cron-scheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self.config.shutdown_timeout)
            self._thread = None

    def _run(self) -> None:
        # 首次扫描推迟一个周期，等各 channel 注册完再投递
        while not self._stop.wait(self._interval):
            self.tick()

    def tick(self, now: float | None = None) -> None:
        now = self._clock() if now is None else now
        for directory, job in self._jobs.due(now):
            try:
                self._fire(directory, job)
            except Exception:
                logger.exception("定时任务执行失败 job=%s dir=%s", job.job_id, directory.name)
            self._jobs.advance(directory, job.job_id, now)

    def _fire(self, directory: Path, job: CronJob) -> None:
        source = parse_session_key(job.session_key)
        if source is None:
            raise ValueError(f"session_key 无法还原: {job.session_key}")
        if job.kind == "prompt":
            self._submit(source, job.text, self.prompts.cron_prompt, thread_id=f"cron-{job.job_id}-{uuid.uuid4().hex[:8]}")
            return
        mails = self._fetch_mail(directory) if self._fetch_mail is not None else None
        if mails is None:
            logger.warning("该用户未绑定邮箱，跳过邮件任务 job=%s dir=%s", job.job_id, directory.name)
            return
        prompt = self.prompts.mail_prompt + (f"\n用户对邮件提醒的要求：{job.text}" if job.text else "")
        for mail in mails:
            self._submit(source, mail.render(), prompt,
                         thread_id=f"mail-{mail.uid}-{uuid.uuid4().hex[:8]}", content=mail.attachments,
                         metadata={"toolset": self.config.notify_toolset})

    def _submit(self, source: SessionSource, text: str, prompt: str, *, thread_id: str,
                content=(), metadata=None) -> None:
        self._gateway.submit(InboundEvent(
            text=text,
            content=list(content),
            source=source.model_copy(update={"thread_id": thread_id, "reply_to_message_id": None}),
            ephemeral_prompt=prompt,
            metadata=metadata or {},
        ))
