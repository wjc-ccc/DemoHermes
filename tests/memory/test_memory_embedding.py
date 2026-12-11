import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from agent.core.memory.memory_embedding import (
    MemoryEmbeddingError, OpenAIEmbedding, cached_embedding,
    validate_vector,
)
from agent.types.memory.items import UserMemoryItem, content_sha256
from agent.types.memory.scope import IdentityScope


def card(identity="a", *, scope="u", vector=(1.0,0.0), **changes):
    payload=dict(applicability="read requests",action="retry once",outcome="succeeded",limitations="never retry writes",outcome_status="success")
    return UserMemoryItem(card_id=identity,kind="reusable_experience",scope_key=IdentityScope(user_id=scope).storage_key,
        payload=payload,keywords=("retry",),embedding={"model":"embed-test","vector":list(vector)},**changes)


def test_embedding_configuration_requires_all_explicit_env_fields():
    assert OpenAIEmbedding.from_env(environ={}) is None
    assert OpenAIEmbedding.from_env(environ={"MEMORY_EMBEDDING_API_KEY": "test"}) is None
    adapter = OpenAIEmbedding.from_env(environ={
        "MEMORY_EMBEDDING_BASE_URL": "https://embedding.invalid/v1",
        "MEMORY_EMBEDDING_API_KEY": "test", "MEMORY_EMBEDDING_MODEL": "embed-test"})
    assert adapter.endpoint == "https://embedding.invalid/v1/embeddings"
    with pytest.raises(MemoryEmbeddingError):
        OpenAIEmbedding("https://secret@embedding.invalid/v1", "test", "test")


def test_embedding_batch_preserves_index_order_and_checks_output_dimensions():
    requests = []

    def send(request):
        requests.append(request)
        return httpx.Response(200, json={"data": [
            {"index": 1, "embedding": [0, 1]}, {"index": 0, "embedding": [1, 0]}]})

    with httpx.Client(transport=httpx.MockTransport(send)) as client:
        adapter = OpenAIEmbedding("https://embedding.invalid/v1", "test", "embed-test", client=client)
        assert adapter.embed_batch(["first", "second"]) == ((1.0, 0.0), (0.0, 1.0))
        assert adapter.dimensions == 2
        assert requests[0].headers["Authorization"] == "Bearer test"
        assert adapter.embed_batch([]) == ()
        assert len(requests) == 1


@pytest.mark.parametrize("vector", [[], [0, 0], [float("nan"), 1], [float("inf")],
                                   [True, 1], ["1", 2]])
def test_embedding_rejects_invalid_vectors(vector):
    with pytest.raises(MemoryEmbeddingError):
        validate_vector(vector)


@pytest.mark.parametrize("data", [
    [{"index": 0, "embedding": [1, 0]}, {"index": 0, "embedding": [1, 0]}],
    [{"index": 0, "embedding": [1, 0]}, {"index": 1, "embedding": [1]}],
    [{"index": True, "embedding": [1, 0]}, {"index": 1, "embedding": [0, 1]}],
    [{"index": 0, "embedding": [1, 0]}],
])
def test_embedding_rejects_malformed_provider_batch(data):
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"data": data}))) as client:
        adapter = OpenAIEmbedding("https://embedding.invalid/v1", "test", "embed-test", client=client)
        with pytest.raises(MemoryEmbeddingError):
            adapter.embed_batch(["one", "two"])


def test_embedding_preserves_long_inputs_and_still_limits_batch_count():
    calls = []
    def handler(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0, 2.0]}], "usage": {"prompt_tokens": 3}})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        adapter = OpenAIEmbedding("https://embedding.invalid/v1", "test", "embed-test", batch_size=1, client=client)
        text = "unicode🙂" * 10000
        assert adapter.embed_batch([text]) == ((1.0, 2.0),)
        assert calls[0]["input"] == [text]
        with pytest.raises(MemoryEmbeddingError, match="batch"):
            adapter.embed_batch(["a", "b"])
        assert len(calls) == 1



def test_embedding_cache_ignores_statistics_but_checks_guidance_and_model():
    original = card()
    changed_stats = original.model_copy(update={"used_count":2})
    assert cached_embedding(changed_stats,"embed-test")== (1.0,0.0)
    assert cached_embedding(original,"other-model") is None
