"""复核协议不得把少字段、矛盾或证据冲突变成正确。"""
import json

import pytest

from scripts.review_golden_answers import parse_review
from agent.types.model import ModelResponse


def request():
    return {'messages':[{'role':'system','content':'test'},{'role':'user','content':json.dumps({'required_facts':[{'id':'F01'},{'id':'F02'}]})}]}


def response():
    answer=lambda:dict(facts={'F01':'met','F02':'met'},extra_error='none',reason='已满足',error_types=[])
    return dict(A=answer(),B=answer(),evidence_status='supported',evidence_note='')


def test_minor_omission_is_still_strict_failure():
    value=response();value['A']['facts']['F02']='missing'
    parsed=parse_review(ModelResponse(text=json.dumps(value),finish_reason='stop'),request())
    assert parsed['A']['correct'] is False
    assert parsed['B']['correct'] is True


def test_contradiction_and_incomplete_protocol():
    value=response();value['A']['extra_error']='present'
    assert parse_review(ModelResponse(text=json.dumps(value),finish_reason='stop'),request())['A']['correct'] is False
    del value['B']['facts']['F02']
    with pytest.raises(ValueError,match='事实键不完整'):
        parse_review(ModelResponse(text=json.dumps(value),finish_reason='stop'),request())


def test_conflicting_evidence_does_not_yield_definite_truth():
    value=response();value['evidence_status']='conflict'
    parsed=parse_review(ModelResponse(text=json.dumps(value),finish_reason='stop'),request())
    assert parsed['A']['correct'] is None
    assert parsed['A']['against_reference_correct'] is True
