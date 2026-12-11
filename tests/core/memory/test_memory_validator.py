"""本地准入只检查当前卡片协议，不调用第二次模型。"""
import pytest
from agent.core.memory.memory_validator import MemoryValidator
from agent.types.memory.extraction import MemoryProposal
from agent.types.memory.items import CardSourceRefItem
from agent.types.memory.scope import IdentityScope


def proposal(kind="ongoing_fact", **changes):
    fields = dict(proposal_id="p1",kind=kind,payload=dict(subject="Atlas",attribute="state",content="Atlas测试通过12项"),
        keywords=("Atlas",),source_refs=(CardSourceRefItem(source_type="message",source_id="m1"),))
    fields.update(changes)
    return MemoryProposal(**fields)


def test_validated_fact_has_only_program_fields():
    result=MemoryValidator().validate(proposal(),scope=IdentityScope(user_id="alice"))
    assert result.accepted and result.user_item.slot_key=="ongoing_fact:atlas:state"
    assert result.user_item.revision==1 and result.user_item.used_count==0


@pytest.mark.parametrize("words,accepted",[((),False),(("pytest",),True),(("pytest",)*9,True),(("a","b","c","d","e","f","g","h","i"),False)])
def test_experience_keywords_are_normalized_and_one_is_enough(words,accepted):
    item=proposal("reusable_experience",payload=dict(applicability="Atlas测试缺少依赖",action="使用项目虚拟环境",outcome="12 passed",limitations="仅限Atlas项目，一次观察",outcome_status="success"),keywords=words)
    assert MemoryValidator().validate(item,scope=IdentityScope(user_id="alice")).accepted==accepted


@pytest.mark.parametrize("scope,text",[(IdentityScope(),"Atlas测试通过12项"),(IdentityScope(user_id="alice"),"api_key=sk-secret")])
def test_sensitive_or_unscoped_fact_is_rejected(scope,text):
    assert not MemoryValidator().validate(proposal(payload=dict(subject="Atlas",attribute="state",content=text)),scope=scope).accepted


@pytest.mark.parametrize("kind,subject,allowed",[("profile","user",True),("profile","Atlas",False),("stable_preference","assistant",True),("stable_preference","Atlas",False)])
def test_personal_kinds_do_not_become_project_constraints(kind,subject,allowed):
    item=proposal(kind,payload=dict(subject=subject,attribute="language",content="以后用中文回答"))
    assert MemoryValidator().validate(item,scope=IdentityScope(user_id="alice")).accepted==allowed
