"""正式提取请求的边界、来源和批次失败语义。"""
import json
import pytest
from agent.core.memory.memory_extractor import MemoryExtractor,MemoryExtractionError
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.types.memory.scope import IdentityScope
from agent.types.model import ModelResponse
from tests.memory.minimal_fixtures import turn,card


def test_empty_model_result_is_valid_without_rule_fallback(tmp_path):
    storage=RuntimeStorage.open(tmp_path/"agent.db");scope=IdentityScope(user_id="alice")
    record,session=turn(storage,scope)
    class Model:
        def chat(self,messages,**kwargs): return ModelResponse(text='{"cards":[],"skipped":[]}')
    result=MemoryExtractor(Model(),storage.memory).extract_batch((record,),(session,))
    assert not result.proposals and len(result.model_calls)==1


@pytest.mark.parametrize("body",["not-json",'{"cards":5}',None])
def test_invalid_model_result_is_job_failure_not_empty_success(tmp_path,body):
    storage=RuntimeStorage.open(tmp_path/"agent.db");scope=IdentityScope(user_id="alice")
    record,session=turn(storage,scope)
    class Model:
        def chat(self,messages,**kwargs):
            if body is None: raise RuntimeError("service unavailable")
            return ModelResponse(text=body)
    with pytest.raises(MemoryExtractionError) as error:
        MemoryExtractor(Model(),storage.memory).extract_batch((record,),(session,))
    assert len(error.value.model_calls)==1


def test_valid_card_survives_one_invalid_item(tmp_path):
    storage=RuntimeStorage.open(tmp_path/"agent.db");scope=IdentityScope(user_id="alice")
    record,session=turn(storage,scope)
    class Model:
        def chat(self,messages,**kwargs):
            return ModelResponse(text=json.dumps({"cards":[{"kind":"invalid"},{"kind":"ongoing_fact","subject":"Atlas","attribute":"state","content":"Atlas测试通过12项","keywords":["Atlas"],"source_turn_refs":["T1"]}],"skipped":[]}))
    result=MemoryExtractor(Model(),storage.memory).extract_batch((record,),(session,))
    assert len(result.proposals)==len(result.issues)==1


def test_interrupted_turn_is_not_extracted(tmp_path):
    storage=RuntimeStorage.open(tmp_path/"agent.db");scope=IdentityScope(user_id="alice")
    record,session=turn(storage,scope)
    with pytest.raises(ValueError):
        MemoryExtractor(object(),storage.memory).extract_batch((record.model_copy(update={"status":"interrupted"}),),(session,))


def test_existing_cards_are_scoped_and_bounded_to_eight(tmp_path):
    storage=RuntimeStorage.open(tmp_path/"agent.db");scope=IdentityScope(user_id="alice")
    for n in range(12): card(storage,scope)
    record,session=turn(storage,scope)
    captured=[]
    class Model:
        def chat(self,messages,**kwargs):
            captured.extend(messages)
            return ModelResponse(text='{"cards":[],"skipped":[]}')
    MemoryExtractor(Model(),storage.memory).extract_batch((record,),(session,))
    assert captured[-1]["content"].count("### Existing card")==8
    assert "Payload:" in captured[-1]["content"]
