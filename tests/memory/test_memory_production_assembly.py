from __future__ import annotations
from agent.types.runtime import RuntimeConfig

from agent import main
from agent.core.runtime import build_runtime
from agent.types.model import ModelResponse
from agent.core.model.registry import ModelRegistry
from agent.types.conversation import Message, Session
import pytest


class _Model:
    name = "fake"

    def __init__(self):
        self.calls = 0

    def chat(self, messages, tools=None, **kwargs):
        self.calls += 1
        return ModelResponse(text="收到")


def test_embedding_worker_has_no_judge_or_generation_model(tmp_path, monkeypatch):
    from agent.types.memory.experience import MemoryExperienceConfig
    from agent.core.memory.memory import Memory
    from agent.core.memory.memory_embedding_worker import MemoryEmbeddingWorker
    from agent.core.memory.memory_embedding import ArkEmbedding
    from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
    import agent.core.provider as provider

    registry = ModelRegistry()
    model = _Model()
    registry.register(model, as_default=True)
    judge, embedding = object(), object()
    monkeypatch.setattr(provider, "build_experience_judge", lambda config, timeout=None, **kwargs: judge)
    monkeypatch.setattr(ArkEmbedding, "from_env", classmethod(lambda cls, config: embedding))
    storage = RuntimeStorage.open(tmp_path / "agent.db")
    built = Memory(storage, registry, root=tmp_path / "memory", project_root=tmp_path,
        )
    consolidator = next(item for item in built._worker._maintenance if isinstance(item, MemoryEmbeddingWorker))
    assert consolidator.embedding is embedding
    assert not hasattr(consolidator, "judge") and not hasattr(consolidator, "model")
    assert model.calls == 0


def test_production_gateway_registers_memory_tools_and_budget(tmp_path, monkeypatch):
    registry = ModelRegistry()
    model = _Model()
    registry.register(model, as_default=True)
    monkeypatch.setattr(ModelRegistry, "default", classmethod(lambda cls, config=None: registry))

    runtime = build_runtime(RuntimeConfig(use_memory=True, data_root=tmp_path))
    try:
        assert {"memory_search", "memory_read", "memory_edit"} <= set(
            runtime.tools.list_tools()
        )
        assert runtime.memory is not None
        assert model.calls == 0
    finally:
        runtime.stop()
