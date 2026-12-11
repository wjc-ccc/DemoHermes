"""Runtime 装配的 Anchor 调用只使用语义 max_tokens，不再另加提供商封顶。"""
import pytest

from agent.core.model.registry import ModelRegistry
from agent.core.runtime import build_runtime
from agent.types.model import ModelResponse
from agent.types.runtime import RuntimeConfig


class CaptureModel:
    name = 'anchor-transport-test'
    model_name = 'test'

    def __init__(self):
        self.calls = []

    def chat(self, messages, tools=None, **kwargs):
        self.calls.append(kwargs)
        return ModelResponse(text='{}', finish_reason='stop')


@pytest.mark.parametrize('semantic_limit, expected', [(None, None), (1500, 1500)])
def test_runtime_anchor_chat_uses_semantic_limit_only(tmp_path, semantic_limit, expected):
    model = CaptureModel()
    models = ModelRegistry()
    models.register(model, as_default=True)
    runtime = build_runtime(RuntimeConfig(use_memory=False, data_root=tmp_path), model_registry=models)
    try:
        output = runtime.agent.perception._anchor_builder(
            {'constraints': {'max_tokens': semantic_limit}})
        assert output == {}
        assert len(model.calls) == 1
        if expected is None:
            assert 'max_tokens' not in model.calls[0]
        else:
            assert model.calls[0]['max_tokens'] == expected
    finally:
        runtime.stop()
