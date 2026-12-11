"""用户级网易邮箱账号 — 存在用户目录的 mail.json

目录是 {users_root}/{memory_scope.storage_key}/，与 jobs.json、mail_state.json、记忆共用归属：
同一个人在不同渠道是不同 scope，各自绑定各自的邮箱，提醒只回到绑定时的那个渠道。
写入先写临时文件再替换。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from pydantic import BaseModel, Field

from .netease import MAIL_STATE_FILE, Mail, NeteaseMailbox

MAIL_ACCOUNT_FILE = "mail.json"
NETEASE_IMAP_HOSTS = {"163.com": "imap.163.com", "126.com": "imap.126.com", "yeah.net": "imap.yeah.net"}


class MailAccount(BaseModel):
    address: str
    auth_code: str
    host: str
    bound_at: float = Field(default_factory=time.time)

    def mailbox(self, *, config=None) -> NeteaseMailbox:
        return NeteaseMailbox(self.address, self.auth_code, host=self.host, config=config)


def netease_host(address: str) -> str | None:
    """网易邮箱地址对应的 IMAP host；不是网易域名返回 None。"""
    local, _, domain = address.strip().lower().rpartition("@")
    return NETEASE_IMAP_HOSTS.get(domain) if local else None


def load_account(directory: Path) -> MailAccount | None:
    path = directory / MAIL_ACCOUNT_FILE
    if not path.exists():
        return None
    return MailAccount.model_validate(json.loads(path.read_text(encoding="utf-8")))


def save_account(directory: Path, account: MailAccount) -> None:
    path = directory / MAIL_ACCOUNT_FILE
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(account.model_dump(mode="json"), ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def is_bound(directory: Path) -> bool:
    return (directory / MAIL_ACCOUNT_FILE).exists()


def poll_new_mail(directory: Path, *, config=None) -> list[Mail] | None:
    """该用户绑定邮箱里的新邮件；未绑定返回 None。"""
    account = load_account(directory)
    if account is None:
        return None
    return account.mailbox(config=config).fetch_new(directory / MAIL_STATE_FILE)
