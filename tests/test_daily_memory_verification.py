"""实际请求核验需发现混入历史或截断卡片。"""
import hashlib

from scripts.daily_memory_verification import verify_answer_request
from scripts.golden_memory_runtime import CARD_ONLY_SYSTEM


def test_card_only_request_checks_history_tools_and_rendering():
    case={"question":"本项目怎么处理？"}
    card={"card_id":"c1","card_revision":1,"kind":"ongoing_fact","rendered_content":"本项目保存草稿","rendered_sha256":hashlib.sha256("本项目保存草稿".encode()).hexdigest()}
    result={"cards":[card],"actual_k":1}
    request={"messages":[{"role":"system","content":CARD_ONLY_SYSTEM},{"role":"system","content":""},
        {"role":"system","content":"<retrieved-cards>\n以下是当前问题检索到的完整记忆卡片。\n\n[card:c1; revision=1; kind=ongoing_fact]\n本项目保存草稿\n</retrieved-cards>"},
        {"role":"user","content":case["question"]}],"tools":None,"options":{"temperature":0,"max_tokens":1200}}
    assert verify_answer_request(case,result,request)==[]
    suffix={**request,"messages":[request["messages"][0],{"role":"user",
        "content":case["question"]+"\n\n"+request["messages"][2]["content"]}]}
    assert verify_answer_request(case,result,suffix,card_placement="question_suffix")==[]
    assert "request_differs_from_question_and_recorded_cards" in verify_answer_request(case,result,suffix)
    request["messages"].insert(2,{"role":"assistant","content":"历史答案"})
    request["tools"]=[{"name":"read_history"}]
    assert set(verify_answer_request(case,result,request))=={"request_differs_from_question_and_recorded_cards","unexpected_tools"}
