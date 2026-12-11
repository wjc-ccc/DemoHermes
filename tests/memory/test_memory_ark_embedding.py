"""方舟向量协议、缓存和生产装配的离线验证，不请求付费服务。"""
import json
from types import SimpleNamespace

import httpx
import pytest

from agent.core.memory.memory import Memory
from agent.core.memory.memory_embedding_worker import MemoryEmbeddingWorker
from agent.core.memory.memory_embedding import ArkEmbedding, MemoryEmbeddingError, cached_embedding
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.types.memory.items import UserMemoryItem, content_sha256
from agent.types.memory.scope import IdentityScope
from agent.types.runtime import RuntimeConfig


BASE_URL = "https://ark.cn-beijing.volces.com/api/plan/v3"
MODEL = "doubao-embedding-vision"


def test_ark_env_requires_separate_key_and_posts_one_card_per_request():
    env = {"MEMORY_EMBEDDING_BASE_URL": BASE_URL, "MEMORY_EMBEDDING_MODEL": MODEL,
           "DOUBAO_API_KEY": "test-ark-api-key"}
    assert ArkEmbedding.from_env(environ=env) is None
    env["MEMORY_EMBEDDING_API_KEY"] = "embedding-key"
    requests = []

    def send(request):
        requests.append(request)
        return httpx.Response(200, json={"data": {"embedding": [1, len(requests)]}})

    with httpx.Client(transport=httpx.MockTransport(send)) as client:
        adapter = ArkEmbedding.from_env(environ=env, client=client)
        assert adapter.embed_batch(["第一张", "第二张"]) == ((1.0, 1.0), (1.0, 2.0))
        assert adapter.embed_batch([]) == ()
        assert len(requests) == 2
        for index, request in enumerate(requests):
            assert str(request.url) == BASE_URL + "/embeddings/multimodal"
            assert request.headers["Authorization"] == "Bearer embedding-key"
            assert json.loads(request.content) == {"model": MODEL, "encoding_format": "float",
                "input": [{"type": "text", "text": ["第一张", "第二张"][index]}]}


@pytest.mark.parametrize("body", [{"data": []}, {"data": {"embedding": [0, 0]}},
                                  {"data": {"embedding": [1]}}, {}])
def test_ark_rejects_wrong_response_or_dimension(body):
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=body))) as client:
        adapter = ArkEmbedding(BASE_URL, "test", MODEL, dimensions=2, client=client)
        with pytest.raises(MemoryEmbeddingError):
            adapter.embed_batch(["卡片"])


def test_ark_vectors_are_persisted_and_unchanged_cards_do_not_call_again(tmp_path):
    storage = RuntimeStorage.open(tmp_path / "memory.db")
    scope = IdentityScope(user_id="test-user")
    calls = []

    def send(request):
        calls.append(request)
        return httpx.Response(200, json={"data": {"embedding": [1, len(calls)]}})

    for identity in ("one", "two"):
        content = "只重试读取请求：" + identity
        storage.memory.put(UserMemoryItem(card_id=identity,kind="reusable_experience",scope_key=scope.storage_key,
            payload=dict(applicability="读取请求",action="重试一次",outcome="成功",limitations="禁止重试写入",outcome_status="success"),keywords=("读取请求",)))
    with httpx.Client(transport=httpx.MockTransport(send)) as client:
        worker = MemoryEmbeddingWorker(storage, embedding=ArkEmbedding(BASE_URL, "test", MODEL, client=client))
        assert worker.run_once(scope).embedded == 2
        assert worker.run_once(scope).embedded == 0
    assert len(calls) == 2
    for identity in ("one", "two"):
        card = storage.memory.get(identity)
        assert cached_embedding(card, MODEL) is not None
        assert card.used_count == card.judge_count == 0
    with storage.db.read() as connection:
        assert connection.execute("SELECT COUNT(*) FROM memory_jobs").fetchone()[0] == 0


def test_production_only_wires_vector_cache_without_merge_models(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMORY_EMBEDDING_BASE_URL", BASE_URL)
    monkeypatch.setenv("MEMORY_EMBEDDING_API_KEY", "test")
    monkeypatch.setenv("MEMORY_EMBEDDING_MODEL", MODEL)
    model = SimpleNamespace(name="test", model_name="main")
    storage = RuntimeStorage.open(tmp_path / "memory.db")
    result = Memory(storage, SimpleNamespace(get=lambda: model),
        root=tmp_path / "memory", project_root=tmp_path,
        )
    maintenance = [step for step in result._worker._maintenance if isinstance(step, MemoryEmbeddingWorker)]
    assert len(maintenance) == 1
    assert isinstance(maintenance[0].embedding, ArkEmbedding)
    assert not hasattr(maintenance[0], "judge") and not hasattr(maintenance[0], "model")
