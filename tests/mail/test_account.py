"""用户目录里的 mail.json：网易域名映射 host，未绑定时不拉信。"""
from agent.core.mail.account import MailAccount, is_bound, load_account, netease_host, poll_new_mail, save_account


def test_netease_host_only_for_netease_domains():
    assert netease_host("me@163.com") == "imap.163.com"
    assert netease_host(" Me@126.COM ") == "imap.126.com"
    assert netease_host("me@yeah.net") == "imap.yeah.net"
    assert netease_host("me@qq.com") is None
    assert netease_host("163.com") is None


def test_save_and_load_roundtrip(tmp_path):
    assert load_account(tmp_path) is None and not is_bound(tmp_path)
    save_account(tmp_path, MailAccount(address="me@163.com", auth_code="auth", host="imap.163.com"))
    account = load_account(tmp_path)
    assert (account.address, account.auth_code, account.host) == ("me@163.com", "auth", "imap.163.com")
    assert is_bound(tmp_path)
    assert account.mailbox().host == "imap.163.com"


def test_poll_returns_none_when_not_bound(tmp_path):
    assert poll_new_mail(tmp_path) is None
