"""
BindMailboxTool — 为当前用户验证并绑定网易邮箱

只写 context.memory_scope 对应的用户目录，模型无法替别人绑定。
只接受私聊、可主动推送的渠道：邮箱属于这个联系方式，提醒也只回到这里。
先登录验证，通过后依次：写 mail.json → 游标定在当前最大 UID → 没有邮件任务就补一条 → 在当前渠道发确认消息。
结果文本不回显授权码。
"""
from __future__ import annotations

import time
from typing import Callable

from agent.core.cron.jobs import CronJob, JobStore
from agent.types.cron import CronConfig
from agent.types.mail import MailConfig
from agent.core.gateway.session_key import parse_session_key
from agent.core.memory.memory_scope import ensure_scope_dir
from agent.core.tools.base import Tool
from agent.types.builtin_tools import BindMailboxToolPolicy
from agent.types.channel import OutboundReply
from agent.types.tools import ToolCallResult, ToolInvocationContext, tool_output
from .account import MailAccount, netease_host, save_account
from .netease import MAIL_STATE_FILE, start_cursor



class BindMailboxTool(Tool):
    name = "bind_mailbox"
    description = (
        "为当前用户绑定网易邮箱（163.com / 126.com / yeah.net），之后有新邮件时在当前私聊提醒。"
        "需要邮箱地址和客户端授权码（网页邮箱「设置 → POP3/SMTP/IMAP」开启 IMAP 后生成，不是登录密码）。"
        "会先登录验证，通过后才保存并开始定时检查。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "address": {"type": "string", "description": "网易邮箱地址"},
            "auth_code": {"type": "string", "description": "客户端授权码"},
            "every_minutes": {"type": "integer", "minimum": 1,
                              "description": "检查间隔分钟"},
        },
        "required": ["address", "auth_code"],
    }
    action_contract = BindMailboxToolPolicy.action_contract

    def __init__(self, jobs: JobStore, *, config: MailConfig | None = None, cron_config: CronConfig | None = None, notify=None) -> None:
        import copy
        self.config = config or MailConfig()
        self.cron_config = cron_config or CronConfig()
        self.parameters = copy.deepcopy(self.parameters)
        self.parameters["properties"]["every_minutes"]["default"] = self.config.every_minutes
        self._jobs = jobs
        self.publish: Callable[[OutboundReply], None] | None = notify

    def execute(self, arguments: dict, *, context: ToolInvocationContext) -> ToolCallResult:
        scope = context.memory_scope
        if scope is None or scope.user_id is None:
            return ToolCallResult(ok=False, error="只能在私聊里绑定邮箱")
        source = parse_session_key(context.session_key)
        if source is None:
            return ToolCallResult(ok=False, error="无法从当前会话还原推送地址，不能绑定邮箱")
        if source.channel in self.cron_config.no_push_channels:
            return ToolCallResult(ok=False, error=f"当前通道 {source.channel} 不能主动推送，请在飞书或微信里绑定")
        address = str(arguments.get("address") or "").strip()
        auth_code = str(arguments.get("auth_code") or "").strip()
        host = netease_host(address)
        if host is None:
            return ToolCallResult(ok=False, error=f"{address!r} 不是网易邮箱（只支持 163.com / 126.com / yeah.net）")
        if not auth_code:
            return ToolCallResult(ok=False, error="缺少客户端授权码")
        every_minutes = int(arguments.get("every_minutes") or self.config.every_minutes)
        if every_minutes < 1:
            return ToolCallResult(ok=False, error="every_minutes 至少为 1")

        account = MailAccount(address=address, auth_code=auth_code, host=host)
        try:
            status = account.mailbox().verify()
        except Exception as exc:
            return ToolCallResult(ok=False, error=f"网易邮箱 {address} 登录验证失败：{exc}")

        directory = ensure_scope_dir(self._jobs.root, scope)
        save_account(directory, account)
        start_cursor(directory / MAIL_STATE_FILE, status)
        job = next((job for job in self._jobs.list(scope) if job.kind == "mail"), None)
        if job is None:
            now = time.time()
            job = self._jobs.add(scope, CronJob(
                kind="mail", session_key=context.session_key,
                every_minutes=every_minutes, next_run=now + every_minutes * 60,
            ))
        when = f"每 {job.every_minutes} 分钟" if job.every_minutes else f"每天 {job.daily}" if job.daily else "按已有任务"
        text = (f"网易邮箱 {address} 已验证并绑定（收件箱 {status.count} 封）。"
                f"之后{when}检查新邮件，值得关注的会在这里提醒你。")
        notified = self.publish is not None
        if notified:
            self.publish(OutboundReply(text=text, source=source.model_copy(update={"reply_to_message_id": None})))
        return ToolCallResult(ok=True, output=tool_output(
            f"{text}（邮件任务 {job.job_id}；确认消息{'已' if notified else '未'}发出）",
            address=address, host=host, job_id=job.job_id, inbox_count=status.count,
        ))
