"""模型只选轮次，来源解析、统计和事务提交由程序完成。"""
import json
import pytest

from agent.types.memory.review_scheduler import MemoryScheduleConfig
from agent.core.memory.memory_batch_reviewer import MemoryBatchReviewer
from agent.core.memory.memory_extractor import MemoryExtractor
from agent.core.memory.memory_review_worker import MemoryReviewWorker
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.types.conversation import Message,ToolCall
from agent.types.memory.scope import IdentityScope
from agent.types.memory.source import TurnRecord
from agent.types.model import ModelResponse


class DraftModel:
    name="test"
    model_name="turn-draft"

    def __init__(self,cards):
        self.cards=cards
        self.requests=[]

    def chat(self,messages,**kwargs):
        self.requests.append(messages)
        return ModelResponse(text=json.dumps({"cards":self.cards,"skipped":[]},ensure_ascii=False))


def source(storage,scope,*,text="请记住项目A的验证经验，仅限本项目。",number=1,result="验收通过：12个测试通过，不能推广到全局环境。",arguments=None):
    session=storage.sessions.get_or_create("source",scope=scope)
    user=session.add_message(Message(message_id=f"user-{number}",role="user",content_text=text,created_at=number*10,turn_id=f"turn-{number}"))
    tool=ToolCall(tool_call_id=f"tool-{number}", session_id=session.session_id, turn_id=f"turn-{number}", tool_name="verify_project", arguments_json=arguments if arguments is not None else {"project":"A"}, status="success", created_at=number*10, finished_at=number*10+1, result_json={**({} or {}), "text": result})
    session.tool_calls.append(tool)
    turn=TurnRecord(turn_id=f"turn-{number}",session_id=session.session_id,user_message_id=user.message_id,
        started_at=number*10,finished_at=number*10+1,status="completed")
    storage.sessions.commit_turn(session,turn,scope=scope)
    return turn,session


def test_turn_selection_resolves_real_sources_without_model_quotes_and_commits(tmp_path):
    storage=RuntimeStorage.open(tmp_path/"runtime.db",memory_schedule_config=MemoryScheduleConfig(batch_turns=1))
    scope=IdentityScope(user_id="u",project_id="A")
    source(storage,scope)
    model=DraftModel([{"kind":"reusable_experience","subject":"A","source_turn_refs":["T1"],
        "applicability":"项目A执行测试时","action":"执行项目测试后验收","outcome":"12个测试通过",
        "limitations":"仅限本项目，不能推广到全局环境","outcome_status":"success","keywords":["测试"]}])
    extractor=MemoryExtractor(model,storage.memory)
    worker=MemoryReviewWorker(storage,MemoryBatchReviewer(extractor),storage.review_committer)
    assert worker.process_pending()==1
    cards=storage.memory.search(scope,"",limit=10)
    assert len(cards)==1
    card=cards[0]
    assert tuple(r.source_id for r in card.source_refs if r.source_type=="message")==("user-1",)
    assert {ref.source_id for ref in card.source_refs}=={"user-1","tool-1"}
    assert card.payload["subject"]=="A"
    assert len(model.requests)==1


def test_explicit_correction_with_tool_evidence_reuses_the_fact_slot(tmp_path):
    storage=RuntimeStorage.open(tmp_path/"runtime.db",memory_schedule_config=MemoryScheduleConfig(batch_turns=1))
    scope=IdentityScope(user_id="u",project_id="A")
    source(storage,scope,text="项目A以后输出目录固定为artifacts/reports，仅限本项目。")
    model=DraftModel([{"kind":"ongoing_fact","subject":"项目A","attribute":"output_dir","content":"项目A以后输出目录固定为artifacts/reports，仅限本项目。","source_turn_refs":["T1"],"keywords":["输出目录"]}])
    extractor=MemoryExtractor(model,storage.memory)
    worker=MemoryReviewWorker(storage,MemoryBatchReviewer(extractor),storage.review_committer)
    assert worker.process_pending()==1
    original=storage.memory.search(scope,"")[0]
    source(storage,scope,number=2,text="更正项目A的输出目录：改为artifacts/weekly，替代artifacts/reports，其余边界不变。")
    model.cards=[{"kind":"ongoing_fact","source_turn_refs":["T1"],"update_card_ref":"C1","content":"项目A输出目录改为artifacts/weekly，仅限本项目。","keywords":["输出目录"]}]
    assert worker.process_pending()==1
    active=storage.memory.search(scope,"")
    assert len(active)==1 and "artifacts/weekly" in active[0].payload["content"]
    assert active[0].slot_key==original.slot_key
    assert storage.memory.get(original.card_id).status.value=="superseded"


def test_changed_target_revision_during_extraction_cannot_be_overwritten(tmp_path):
    from agent.types.memory.items import UserMemoryItem,content_sha256
    from agent.types.memory.items import CardSourceRefItem
    from datetime import datetime,timezone
    storage=RuntimeStorage.open(tmp_path/"runtime.db",memory_schedule_config=MemoryScheduleConfig(batch_turns=1))
    scope=IdentityScope(user_id="u",project_id="A")
    original=storage.memory.put(UserMemoryItem(card_id="original",kind="ongoing_fact",scope_key=scope.storage_key,
        slot_key="ongoing_fact:a:output_dir",payload=dict(subject="A",attribute="output_dir",content="项目A目录artifacts/reports"),
        keywords=("目录",),source_refs=(CardSourceRefItem(source_type="message",source_id="old"),)))
    source(storage,scope,text="更正项目A目录改为artifacts/weekly，仅限本项目。")
    class ConcurrentModel(DraftModel):
        def chat(self,*args,**kwargs):
            storage.memory.put(original.model_copy(update={"payload":{**original.payload,"content":"项目A目录artifacts/new"}}),expected_revision=1)
            return super().chat(*args,**kwargs)
    model=ConcurrentModel([{"kind":"ongoing_fact","update_card_ref":"C1","source_turn_refs":["T1"],"content":"项目A目录改为artifacts/weekly，仅限本项目。","keywords":["目录"]}])
    extractor=MemoryExtractor(model,storage.memory)
    worker=MemoryReviewWorker(storage,MemoryBatchReviewer(extractor),storage.review_committer)
    assert worker.process_pending()==1
    assert storage.memory.get("original").payload["content"]=="项目A目录artifacts/new"
    assert storage.memory.get("original").status.value=="active"
    assert len(storage.memory.search(scope,""))==1


def test_same_turn_fragments_are_validated_against_only_the_visible_piece(tmp_path):
    storage=RuntimeStorage.open(tmp_path/"fragments.db",memory_schedule_config=MemoryScheduleConfig(automatic=False))
    scope=IdentityScope(user_id="u",project_id="A")
    turn,session=source(storage,scope,text="本次诊断记录。"*3000+"末尾记录数字42。")
    model=DraftModel([{"kind":"ongoing_fact","subject":"A","attribute":"observed_number",
        "content":"本次诊断记录数字为42。","source_turn_refs":["T1"],"keywords":["诊断记录"]}])
    extractor=MemoryExtractor(model,storage.memory,config=__import__("agent.types.memory.extractor",fromlist=["MemoryExtractionConfig"]).MemoryExtractionConfig())
    result=MemoryBatchReviewer(extractor).review_batch((turn,),(session,))
    assert len(model.requests)>1
    assert len(tuple(candidate.user_item for candidate in result.candidates if candidate.accepted))==1
    assert any("unsupported_numeric_claim" in value.validation_codes for value in result.candidates)
    accepted={value.proposal_id for value in result.candidates if value.accepted}
    for proposal in result.candidates:
        if proposal.proposal_id in accepted:
            assert "42" in "".join(proposal.source_texts.values())


def test_explicit_project_source_cannot_update_another_project_slot(tmp_path):
    from agent.types.memory.items import UserMemoryItem,content_sha256
    storage=RuntimeStorage.open(tmp_path/"projects.db",memory_schedule_config=MemoryScheduleConfig(automatic=False))
    scope=IdentityScope(user_id="u")
    text="项目【B】输出目录为artifacts/reports。"
    storage.memory.put(UserMemoryItem(card_id="other",kind="ongoing_fact",scope_key=scope.storage_key,
        slot_key="ongoing_fact:b:output_dir",payload=dict(subject="B",attribute="output_dir",content=text),keywords=("输出目录",)))
    turn,session=source(storage,scope,text="项目【A】更正输出目录为artifacts/weekly。")
    model=DraftModel([{"kind":"ongoing_fact","update_card_ref":"C1","source_turn_refs":["T1"],
        "content":"项目【A】输出目录为artifacts/weekly。","keywords":["输出目录"]}])
    result=MemoryExtractor(model,storage.memory).extract_batch((turn,),(session,))
    assert not result.proposals and result.issues


@pytest.mark.parametrize("tool_result",["工具步骤已执行，业务验收结果尚不可用。\n",""])
def test_actual_tool_arguments_support_the_executed_action_without_echoing_in_stdout(tmp_path,tool_result):
    storage=RuntimeStorage.open(tmp_path/"arguments.db",memory_schedule_config=MemoryScheduleConfig(automatic=False))
    scope=IdentityScope(user_id="u",project_id="A")
    turn,session=source(storage,scope,text="  项目A执行本次受控验证，仅本项目。\n",arguments={"attempt_limit":37},
        result=tool_result)
    model=DraftModel([{"kind":"reusable_experience","subject":"A","source_turn_refs":["T1"],
        "applicability":"项目A执行受控验证时","action":"将attempt_limit设为37执行验证",
        "outcome":"步骤已执行，业务验收结果尚不可用","limitations":"仅本项目的一次观察，不能宣称业务验收成功",
        "outcome_status":"observed","keywords":["attempt_limit"]}])
    result=MemoryBatchReviewer(MemoryExtractor(model,storage.memory)).review_batch((turn,),(session,))
    assert len(tuple(candidate.user_item for candidate in result.candidates if candidate.accepted))==1 and len(model.requests)==1
    assert {ref.source_id for ref in tuple(candidate.user_item for candidate in result.candidates if candidate.accepted)[0].source_refs}=={"user-1","tool-1"}
