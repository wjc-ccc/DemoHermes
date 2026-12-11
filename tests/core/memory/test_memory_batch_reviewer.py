"""真实来源片段通过正式解析器进入本地校验。"""
import json
from agent.core.memory.memory_batch_reviewer import MemoryBatchReviewer
from agent.core.memory.memory_extractor import MemoryExtractor
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.types.memory.scope import IdentityScope
from agent.types.model import ModelResponse
from tests.memory.minimal_fixtures import turn


def review(tmp_path,text,drafts,*,recalled=False):
    storage=RuntimeStorage.open(tmp_path/"agent.db");scope=IdentityScope(user_id="alice")
    record,session=turn(storage,scope,text)
    if recalled:
        session.messages[0].source_type="system_injected"
    class Model:
        def chat(self,messages,**kwargs):
            return ModelResponse(text=json.dumps({"cards":drafts,"skipped":[]}))
    return MemoryBatchReviewer(MemoryExtractor(Model(),storage.memory)).review_batch((record,),(session,))


def fact(attribute="state",content="Atlas正在验证新版本"):
    return dict(kind="ongoing_fact",subject="Atlas",attribute=attribute,content=content,keywords=["Atlas"],source_turn_refs=["T1"])


def test_user_source_is_accepted_and_recalled_source_is_not(tmp_path):
    good=review(tmp_path/"a","Atlas正在验证新版本",[fact()])
    bad=review(tmp_path/"b","Atlas正在验证新版本",[fact()],recalled=True)
    assert len(tuple(candidate.user_item for candidate in good.candidates if candidate.accepted))==1 and not tuple(candidate.user_item for candidate in bad.candidates if candidate.accepted)
    assert "untrusted_source" in bad.candidates[0].validation_codes


def test_model_claim_requires_overlap_with_cited_source(tmp_path):
    result=review(tmp_path,"今天吃饭",[fact()])
    assert not tuple(candidate.user_item for candidate in result.candidates if candidate.accepted) and "claim_without_source_overlap" in result.candidates[0].validation_codes


def test_one_source_can_yield_two_independent_supported_cards(tmp_path):
    result=review(tmp_path,"Atlas正在验证新版本，Atlas使用Python3.11",[fact(),fact("python_version","Atlas使用Python3.11")])
    assert len(tuple(candidate.user_item for candidate in result.candidates if candidate.accepted))==2 and len({c.slot_key for c in tuple(candidate.user_item for candidate in result.candidates if candidate.accepted)})==2


def test_model_cannot_add_version_missing_from_source(tmp_path):
    result=review(tmp_path,"Atlas正在验证新版本",[fact("python_version","Atlas使用Python3.11")])
    assert not tuple(candidate.user_item for candidate in result.candidates if candidate.accepted) and "unsupported_numeric_claim" in result.candidates[0].validation_codes
