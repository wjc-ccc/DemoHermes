"""提取只输出语义和轮次短编号，程序绑定来源与默认值。"""
import pytest
from agent.core.memory.memory_extractor import MemoryExtractor, MemoryExtractionError
from agent.core.memory.memory_batch_reviewer import MemoryBatchReviewer
from tests.memory.extraction_fixtures import EmptyCards, source_batch
from tests.prompt_fakes import memory_output

FACT = dict(kind="stable_preference", subject="assistant", attribute="response_language",
            content="以后请用中文回答", source_turn_refs=["T1"])

class Model:
    def __init__(self, cards=(), skipped=(), raw=None):
        self.cards, self.skipped, self.raw, self.inputs = cards, skipped, raw, []
    def chat(self, messages):
        self.inputs.append(messages)
        return {"text": self.raw if self.raw is not None else memory_output(self.cards, skipped=self.skipped)}

def test_program_generates_sources_defaults_without_model_quotes():
    model=Model([FACT])
    result=MemoryBatchReviewer(MemoryExtractor(model,EmptyCards())).review_batch(*source_batch())
    card=tuple(candidate.user_item for candidate in result.candidates if candidate.accepted)[0]
    assert card.revision==1 and card.used_count==0
    assert card.source_refs[0].source_id=="m1"
    assert len(model.inputs)==1

@pytest.mark.parametrize("field,value", [("card_id","chosen"),("scope",{}),("confidence",.9),
    ("summary","重复"),("metadata",{"recall_enabled":False}),("source_message_ids",["m1"]),
    ("evidence_quotes",{"m1":"以后请用中文回答"}),("retention_reason","长期")])
def test_program_owned_fields_are_not_model_wire_fields(field,value):
    batch=MemoryExtractor(Model([{**FACT,field:value}]),EmptyCards()).extract_batch(*source_batch())
    assert not batch.proposals and batch.issues[0].code=="invalid_model_item"

@pytest.mark.parametrize("refs",[[],["m1"],["t1"],["T9"],["T1","T9"]])
def test_external_or_real_ids_cannot_be_used_as_short_refs(refs):
    batch=MemoryExtractor(Model([{**FACT,"source_turn_refs":refs}]),EmptyCards()).extract_batch(*source_batch())
    assert not batch.proposals and len(batch.model_calls)==1

def test_skip_has_runtime_provenance_without_another_call():
    model=Model(skipped=[dict(source_turn_refs=["T1"],reason="仅本轮临时练习")])
    result=MemoryBatchReviewer(MemoryExtractor(model,EmptyCards())).review_batch(*source_batch("今天列清单"))
    assert not tuple(candidate.user_item for candidate in result.candidates if candidate.accepted) and len(result.skipped)==1
    assert result.skipped[0].source_turn_refs==("T1",)
    assert tuple(ref.source_id for ref in result.skipped[0].source_refs)==("m1",)
    assert len(model.inputs)==1

def test_failed_json_keeps_one_attempt():
    model=Model(raw="not-json")
    with pytest.raises(MemoryExtractionError) as caught:
        MemoryExtractor(model,EmptyCards()).extract_batch(*source_batch())
    assert caught.value.raw_response=="not-json" and len(caught.value.model_calls)==len(model.inputs)==1

@pytest.mark.parametrize("text,card,code",[
    ("这是同事的口味，不能当我的口味。",dict(kind="profile",subject="user",attribute="coffee",content="用户不喜欢咖啡"),"explicit_source_exclusion"),
    ("设备能否读取这种格式，还没有验证。",dict(kind="ongoing_fact",subject="device",attribute="format",content="设备读取格式还没有验证"),"unconfirmed_capability_only"),
    ("DemoCursor 正在开发。",dict(kind="ongoing_fact",subject="DemoCursor",attribute="python",content="DemoCursor 使用 Python 3.11"),"unsupported_numeric_claim")])
def test_unsupported_claims_are_still_locally_rejected(text,card,code):
    model=Model([{**card,"source_turn_refs":["T1"]}])
    result=MemoryBatchReviewer(MemoryExtractor(model,EmptyCards())).review_batch(*source_batch(text))
    assert not tuple(candidate.user_item for candidate in result.candidates if candidate.accepted) and code in result.candidates[0].validation_codes
    assert len(model.inputs)==1

def test_keywords_are_normalized_deduplicated_and_generic_removed():
    text="这台打印机改用灰度后条纹消失，只验证一次。"
    card=dict(kind="reusable_experience",source_turn_refs=["T1"],applicability="这台打印机",action="改用灰度",outcome="条纹消失",limitations="仅本次设备",outcome_status="success",keywords=["项目"," 灰度 ","灰度"])
    result=MemoryBatchReviewer(MemoryExtractor(Model([card]),EmptyCards())).review_batch(*source_batch(text))
    assert tuple(candidate.user_item for candidate in result.candidates if candidate.accepted)[0].keywords==("灰度",)

def test_full_middle_and_tail_survive_bounded_groups():
    text="临时记录。"*1000+"中段独有。"+"记录。"*1000+"最终更正：以后中文回复。"
    model=Model()
    MemoryExtractor(model,EmptyCards(),config=__import__("agent.types.memory.extractor",fromlist=["MemoryExtractionConfig"]).MemoryExtractionConfig()).extract_batch(*source_batch(text))
    assert any("中段独有。" in m[-1]["content"] for m in model.inputs)
    assert any("最终更正：以后中文回复。" in m[-1]["content"] for m in model.inputs)
    assert model.inputs

def test_team_schedule_is_fact_but_expressed_preference_is_allowed():
    text="研究小组的内部讨论固定每周四举行。"
    batch=MemoryExtractor(Model([{**FACT,"content":text}]),EmptyCards()).extract_batch(*source_batch(text))
    assert not batch.proposals and batch.issues
    text="我偏好把团队内部讨论固定在周四。"
    result=MemoryBatchReviewer(MemoryExtractor(Model([{**FACT,"content":text}]),EmptyCards())).review_batch(*source_batch(text))
    assert len(tuple(candidate.user_item for candidate in result.candidates if candidate.accepted))==1
