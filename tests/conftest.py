"""Gateway 测试使用独立临时 SQLite，会话提交路径与 Runtime 一致。"""
import pytest

from agent.core.storage.sqlite.runtime_storage import RuntimeStorage


@pytest.fixture
def session_store(tmp_path):
    return RuntimeStorage.open(tmp_path / "agent.db").sessions


@pytest.fixture(autouse=True)
def offline_runtime_credentials(monkeypatch):
    """离线测试不继承本机渠道和判官凭据；各测试可显式设置自己的替身凭据。"""
    for name in ("FEISHU_APP_ID", "FEISHU_APP_SECRET", "QQ_APP_ID", "QQ_CLIENT_SECRET",
                 "WEIXIN_TOKEN", "JEVMODEL_API_KEY", "MEMORY_JEV_API_KEY", "ARK_API_KEY",
                 "MEMORY_EMBEDDING_API_KEY"):
        monkeypatch.setenv(name, "")
    import agent.core.provider as provider
    monkeypatch.setattr(provider, "JEVMODEL_API_KEY", None)
