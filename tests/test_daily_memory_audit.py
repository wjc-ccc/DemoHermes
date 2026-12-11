"""覆盖审计只解释冻结结果，不修改生产卡片。"""
import pytest

from scripts.daily_memory_audit import classify_failures,coverage_result


@pytest.mark.parametrize("raw",[None,[],{"facts":None},{"facts":[{"id":"method","status":"supported","supports":None}]}])
def test_missing_or_invalid_coverage_evidence_stays_uncertain(raw):
    result=coverage_result({"required_facts":[{"id":"method"}]},[{"card_id":"c1","text":"项目A采用方法B"}],raw)
    assert result["uncertain"]==1
    assert result["supported"]==0


def test_coverage_requires_quote_from_the_named_card():
    case={"required_facts":[{"id":"method"}]}
    cards=[{"card_id":"c1","text":"项目A采用方法B"}]
    raw={"facts":[{"id":"method","status":"supported","supports":[{"card_id":"c1","quote":"项目A采用方法B"}]}]}
    assert coverage_result(case,cards,raw)["supported"]==1
    raw["facts"][0]["supports"][0]["card_id"]="c2"
    assert coverage_result(case,cards,raw)["uncertain"]==1


def test_classification_separates_source_extraction_retrieval_and_use():
    result={"source_status":"completed","facts":[
        {"id":"missing","status":"missing","supports":[]},
        {"id":"unknown","status":"uncertain","supports":[]},
        {"id":"recall","status":"supported","supports":[{"card_id":"c1"},{"card_id":"c2"}]},
        {"id":"use","status":"supported","supports":[{"card_id":"c1"}]},
        {"id":"ok","status":"supported","supports":[{"card_id":"c1"}]}]}
    answer={"cards":[{"card_id":"c1"}],"score":{"facts":[{"id":"ok","status":"present"}]}}
    assert {row["fact_id"]:row["stage"] for row in classify_failures(result,answer)}=={
        "missing":"extraction_missing","unknown":"coverage_uncertain","recall":"retrieval_missing","use":"answer_use_failed"}
    result["source_status"]="source_incomplete"
    assert all(row["stage"]=="source_execution_or_extraction_failed" for row in classify_failures(result,answer))
