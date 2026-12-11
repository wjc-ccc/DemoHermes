"""Configuration changes must reach behavior, model schemas and persistent owners."""
from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import Path
import re

import pytest

from agent.core.memory.memory_bm25 import MemoryBM25
from agent.core.memory.memory_claim_evidence import explicit_user_statement
from agent.core.memory.memory_validator import MemoryValidator
from agent.core.perception.perception_engine import PerceptionBuilder
from agent.core.storage.sqlite.memory_jobs import enqueue_memory_job
from agent.core.storage.sqlite.memory_retrieval import MemoryRetriever
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.core.tools.bash_tools import BashTool
from agent.core.tools.file_tools import ReadFileTool
from agent.core.memory.tools import MemorySearchTool
from agent.types.action.policy import ToolPolicy
from agent.types.bash_tools import BashConfig
from agent.types.builtin_tools import ToolPolicyConfig
from agent.types.conversation import Message, Session
from agent.types.file_tools import FileToolsConfig
from agent.types.gateway import GatewayConfig
from agent.types.memory.claim_evidence import MemoryEvidenceConfig
from agent.types.memory.context_loader import MemoryContextConfig
from agent.types.memory.extraction import MemoryProposal
from agent.types.memory.retrieval import MemoryRetrievalConfig
from agent.types.memory.review_worker import MemoryReviewConfig
from agent.types.memory.scope import IdentityScope
from agent.types.memory.validation import MemoryValidationConfig
from agent.types.observability import ObservabilityConfig
from agent.types.prompt import PromptConfig
from agent.types.runtime import RuntimeConfig
from agent.types.storage import StorageConfig
from agent.types.tools import ToolInvocationContext
from tests.memory.minimal_fixtures import card


def test_json_mapping_loads_real_nested_types_and_rejects_typos():
    config = RuntimeConfig.from_dict({
        "data_root": "example-data",
        "gateway_config": {"workers": 3},
        "channel_config": {"qq": {"reconnect_backoff": [1, 2]}},
    })
    assert config.data_root == Path("example-data")
    assert config.gateway_config.workers == 3
    assert config.channel_config.qq.reconnect_backoff == (1.0, 2.0)
    with pytest.raises(ValueError, match="unknown"):
        RuntimeConfig.from_dict({"memory_context_config": {"experience_limt": 5}})
    with pytest.raises(ValueError):
        RuntimeConfig(gateway_config={"workers": 3})
    with pytest.raises((FrozenInstanceError, ValueError)):
        config.gateway_config.workers = 8


@pytest.mark.parametrize("values", [
    {"gateway_config": {"workers": 0}},
    {"gateway_config": {"ask_timeout": float("nan")}},
    {"memory_review_config": {"poll_interval": 0}},
    {"memory_review_config": {"renewal_ratio": 1}},
    {"memory_experience_config": {"embedding_timeout_seconds": float("inf")}},
    {"perception_config": {"anchor_config": {"max_workers": True}}},
    {"bash_config": {"default_timeout_ms": 200, "max_timeout_ms": 100}},
])
def test_invalid_policy_values_fail_during_loading(values):
    with pytest.raises(ValueError):
        RuntimeConfig.from_dict(values)


def test_runtime_propagates_same_policies_to_their_owners(tmp_path, monkeypatch):
    from agent.core.runtime import build_runtime
    from agent.types.model import ModelResponse
    import agent.core.provider as provider

    monkeypatch.setattr(provider, "JEVMODEL_API_KEY", None)

    class Models:
        def get(self):
            return type("Model", (), {"chat": lambda self, *a, **kw: ModelResponse(text="ok")})()

    gateway = GatewayConfig(workers=3, ask_timeout=9)
    storage = StorageConfig(timeout_seconds=0.25)
    observation = ObservabilityConfig(event_queue_size=7, trace_window=2)
    prompts = PromptConfig(system_prompt="配置中的系统指令")
    policy = ToolPolicy(when_to_use="test", when_not_to_use="test", max_calls_per_turn=2)
    runtime = build_runtime(RuntimeConfig(
        use_memory=False, data_root=tmp_path, gateway_config=gateway,
    ), model_registry=Models())
    try:
        assert runtime.gateway.config is gateway
        assert runtime.gateway._workers == 3
        assert runtime.agent.perception.prompts.system_prompt
        assert runtime.tools.get("calculator").action_contract.policy.when_to_use
    finally:
        runtime.stop()


def test_memory_lease_and_renewal_share_the_review_policy(tmp_path):
    review = MemoryReviewConfig(lease_seconds=1.25, max_attempts=1)
    storage = RuntimeStorage.open(tmp_path / "agent.db", memory_review_config=review)
    with storage.db.write() as conn:
        enqueue_memory_job(conn, scope_key="scope", job_type="extract", input={"turn_ids": []},
                           identity="job", now=1000)
    job = storage.memory_jobs.claim(job_type="extract", now=1000)
    assert job.lease_expires_at == 2250
    storage.memory_jobs.renew(job, now=1100)
    assert storage.memory_jobs.get(job.job_id).lease_expires_at == 2350
    storage.memory_jobs.fail(job, "failed", now=1200)
    assert storage.memory_jobs.get(job.job_id).status == "failed"


def test_experience_recall_can_exceed_the_former_three_card_cap(tmp_path):
    storage = RuntimeStorage.open(tmp_path / "agent.db")
    scope = IdentityScope(user_id="user")
    for _ in range(6):
        card(storage, scope)
    retriever = MemoryRetriever(storage.db, context_config=MemoryContextConfig(experience_limit=5))
    assert len(retriever.recall(scope, "Atlas")) == 5
    assert len(retriever.recall(scope, "Atlas", limit=6)) == 6
    assert retriever.explain_recall(scope, "Atlas")["effective_limit"] == 5


def test_source_lookup_obeys_the_same_search_cap(tmp_path):
    storage = RuntimeStorage.open(tmp_path / "agent.db")
    scope = IdentityScope(user_id="u")
    for _ in range(4):
        card(storage, scope, source="source-message")
    retriever = MemoryRetriever(storage.db, config=MemoryRetrievalConfig(max_search_limit=2))
    assert len(retriever.search(scope, "", source_message_ids=["source-message"], limit=20)) == 2


def test_file_and_memory_schemas_follow_effective_limits(tmp_path):
    path = tmp_path / "text.txt"
    path.write_text("one\ntwo", encoding="utf-8")
    tool = ReadFileTool(config=FileToolsConfig(read_page_lines=1))
    context = ToolInvocationContext(session_id="s", turn_id="t")
    result = tool.execute({"file_path": str(path)}, context=context)
    assert result.ok and result.output["full_read"] is False
    assert tool.parameters["properties"]["limit"]["default"] == 1
    bash = BashTool(config=BashConfig(default_timeout_ms=20, max_timeout_ms=40))
    assert bash.parameters["properties"]["timeout"]["maximum"] == 40
    assert bash.action_contract.policy.timeout_s == 0.04
    storage = RuntimeStorage.open(tmp_path / "agent.db")
    config = MemoryRetrievalConfig(max_search_limit=2, query_chars=10)
    search = MemorySearchTool(MemoryRetriever(storage.db, config=config))
    assert search.parameters["properties"]["limit"]["maximum"] == 2
    assert search.parameters["properties"]["query"]["maxLength"] == 10


def test_custom_token_rules_and_evidence_rules_change_matching():
    default = MemoryBM25()
    custom = MemoryBM25(config=MemoryRetrievalConfig(generic_terms=frozenset({"atlas"})))
    assert default._encoded("Atlas")
    assert custom._encoded("Atlas") == []
    assert not explicit_user_statement("保留这个结论")
    assert explicit_user_statement("保留这个结论", config=MemoryEvidenceConfig(explicit_requests=("保留",)))


def test_card_length_validation_consumes_its_policy():
    from agent.types.memory.categories import UserCardKind
    from agent.types.memory.items import CardSourceRefItem

    proposal = MemoryProposal(proposal_id="p", kind=UserCardKind.ONGOING_FACT,
        payload={"subject": "Atlas", "attribute": "state", "content": "Atlas 项目正在验收"},
        source_refs=(CardSourceRefItem(source_type="message", source_id="m"),))
    scope = IdentityScope(user_id="u")
    assert MemoryValidator().validate(proposal, scope=scope).accepted
    result = MemoryValidator(config=MemoryValidationConfig(fact_chars=3)).validate(proposal, scope=scope)
    assert "card_claim_too_long" in result.validation_codes


def test_keyword_limit_is_not_reclamped_by_the_persisted_card_schema(tmp_path):
    storage = RuntimeStorage.open(tmp_path / "agent.db")
    scope = IdentityScope(user_id="u")
    existing = card(storage, scope)
    from agent.types.memory.items import CardSourceRefItem
    proposal = MemoryProposal(proposal_id="p", kind=existing.kind, payload=existing.payload,
        keywords=tuple(f"specific_word_{i}" for i in range(9)),
        source_refs=(CardSourceRefItem(source_type="message", source_id="m"),))
    assert not MemoryValidator().validate(proposal, scope=scope).accepted
    result = MemoryValidator(config=MemoryValidationConfig(max_keywords=9)).validate(proposal, scope=scope)
    assert result.accepted and len(result.user_item.keywords) == 9
    assert "1到9个" in PromptConfig().render_memory_extraction(max_keywords=9)


def test_custom_system_prompt_reaches_perception_messages():
    config = PromptConfig(system_prompt="custom system prompt")
    result = PerceptionBuilder(prompt_config=config).build(Session(messages=[Message(role="user", content_text="hi")]))
    assert result.messages[0]["content"] == "custom system prompt"


def test_memory_prompt_overrides_survive_freezing(tmp_path):
    from types import SimpleNamespace
    from agent.core.memory.memory_context_loader import MemoryContextLoader
    from agent.core.storage.sqlite.markdown_documents import MarkdownDocuments
    from agent.types.memory.markdown_documents import MemoryDocumentConfig

    class Retriever:
        def recall(self, *args, **kwargs):
            return [SimpleNamespace(reference="card:example", match_reason="keyword",
                                    content="observed experience", snippet="", card_id=None, revision=None)]

    prompts = PromptConfig(memory_context_note="custom manual note", memory_experience_note="custom experience note")
    documents = MarkdownDocuments(tmp_path, config=MemoryDocumentConfig(manual_filename="notes.md"))
    loader = MemoryContextLoader(tmp_path, documents=documents, prompt_config=prompts, experience_retriever=Retriever())
    snapshot = loader.freeze(IdentityScope(user_id="u"), session_id="s", query="Atlas", persist=False)
    assert snapshot.prompts is prompts
    assert snapshot.documents[0].source == "user:notes.md"
    assert "custom manual note" in snapshot.render_manual()
    assert "custom experience note" in snapshot.render_experience()


def test_storage_default_page_sizes_come_from_the_policy(tmp_path):
    config = StorageConfig(list_limit=2, memory_list_limit=1)
    storage = RuntimeStorage.open(tmp_path / "agent.db", storage_config=config)
    scope = IdentityScope(user_id="u")
    for i in range(3):
        card(storage, scope)
        with storage.db.write() as conn:
            enqueue_memory_job(conn, scope_key=scope.storage_key, job_type="extract", input={"turn_ids": []},
                               identity=f"job-{i}", now=i)
    assert len(storage.memory.search(scope)) == 1
    assert len(storage.memory.search(scope, limit=20)) == 2
    assert len(storage.memory_jobs.list()) == 2
    assert len(storage.memory_jobs.list(limit=3)) == 3


def test_bounded_message_bus_can_close_with_a_full_queue():
    from agent.core.gateway.message_bus import MessageBus
    from agent.types.channel import InboundEvent
    bus = MessageBus(maxsize=1)
    event = InboundEvent(text="queued")
    bus.publish_inbound(event)
    bus.close()
    assert bus.next_inbound() is event
    assert bus.next_inbound() is None
