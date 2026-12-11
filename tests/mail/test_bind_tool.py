"""bind_mailbox：先验证再落盘；只给私聊、可推送渠道的当前用户；确认消息回到当前会话。"""
import json

import pytest

from agent.core.cron.jobs import JobStore
from agent.core.gateway.session_key import build_session_key
from agent.core.mail.account import MailAccount, load_account
from agent.core.mail.bind_tool import BindMailboxTool
from agent.core.mail.netease import MailboxStatus
from agent.core.memory.memory_scope import build_memory_scope
from agent.types.channel import SessionSource
from agent.types.tools import ToolInvocationContext

ALICE = SessionSource(channel="feishu", chat_id="oc_alice", chat_type="dm", user_id="ou_alice",
                      reply_to_message_id="om_bind")
SCOPE = build_memory_scope(ALICE)


class _Mailbox:
    def __init__(self, error: Exception | None = None):
        self.error = error

    def verify(self):
        if self.error is not None:
            raise self.error
        return MailboxStatus(uidvalidity="1", last_uid=42, count=3)


def _ctx(source: SessionSource) -> ToolInvocationContext:
    return ToolInvocationContext(session_key=build_session_key(source), memory_scope=build_memory_scope(source))


@pytest.fixture
def tool(tmp_path, monkeypatch):
    monkeypatch.setattr(MailAccount, "mailbox", lambda self: _Mailbox())
    tool = BindMailboxTool(JobStore(tmp_path))
    tool.sent = []
    tool.publish = tool.sent.append
    return tool


def _bind(tool, source=ALICE, **over):
    return tool.execute({"address": "me@163.com", "auth_code": "secret-code", **over}, context=_ctx(source))


def test_bind_saves_account_cursor_job_and_confirms(tool, tmp_path):
    result = _bind(tool)
    assert result.ok, result.error
    directory = tmp_path / SCOPE.storage_key

    assert load_account(directory).host == "imap.163.com"
    assert json.loads((directory / "mail_state.json").read_text(encoding="utf-8")) == {"uidvalidity": "1", "last_uid": 42}
    jobs = JobStore(tmp_path).list(SCOPE)
    assert [(job.kind, job.every_minutes, job.session_key) for job in jobs] == [("mail", 30, build_session_key(ALICE))]

    [reply] = tool.sent
    assert "me@163.com" in reply.text and "网易邮箱" in reply.text and "3 封" in reply.text
    assert reply.source.chat_id == "oc_alice" and reply.source.reply_to_message_id is None
    assert "secret-code" not in result.text and "secret-code" not in reply.text


def test_rebind_keeps_single_mail_job(tool, tmp_path):
    assert _bind(tool).ok
    assert _bind(tool, every_minutes=5).ok
    assert len(JobStore(tmp_path).list(SCOPE)) == 1


def test_rejects_group_chat_and_unpushable_channel(tool):
    group = SessionSource(channel="feishu", chat_id="oc_group", chat_type="group", user_id="ou_alice")
    cli = SessionSource(channel="cli", chat_id="local", chat_type="dm", user_id="u1")
    assert _bind(tool, group).ok is False
    assert _bind(tool, cli).ok is False
    assert tool.sent == []


def test_rejects_non_netease_address(tool, tmp_path):
    result = _bind(tool, address="me@qq.com")
    assert result.ok is False and "网易" in result.error
    assert not (tmp_path / SCOPE.storage_key / "mail.json").exists()


def test_login_failure_writes_nothing(tool, tmp_path, monkeypatch):
    monkeypatch.setattr(MailAccount, "mailbox", lambda self: _Mailbox(RuntimeError("LOGIN failed")))
    result = _bind(tool)
    assert result.ok is False and "LOGIN failed" in result.error
    assert not (tmp_path / SCOPE.storage_key).exists()
    assert tool.sent == []
