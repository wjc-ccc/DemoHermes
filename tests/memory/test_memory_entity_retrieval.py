"""共享记忆库应先匹配问题明确提及的项目，再比较项目内相关性与反馈。"""
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.core.storage.sqlite.memory_retrieval import MemoryRetriever
from agent.types.memory.items import UserMemoryItem,content_sha256
from agent.types.memory.scope import IdentityScope


def test_explicit_project_is_not_buried_by_generic_terms(tmp_path):
    store=RuntimeStorage.open(tmp_path/"cards.db")
    scope=IdentityScope(user_id="u")
    for number in range(40):
        identity=f"noise-{number}"
        text="其他项目的输出目录要求、操作限制与适用范围。"
        store.memory.put(UserMemoryItem(card_id=identity,scope_key=scope.storage_key,kind="ongoing_fact",
            slot_key=f"ongoing_fact:other_{number}:policy",payload=dict(subject=f"other_{number}",attribute="policy",content=text),keywords=("输出目录","操作限制","适用范围")))
    text="项目日常-python_env_01-requirement固定输出到artifacts/reports。"
    store.memory.put(UserMemoryItem(card_id="target",scope_key=scope.storage_key,kind="ongoing_fact",
        slot_key="ongoing_fact:日常_python_env_01_requirement:output_dir",payload=dict(subject="日常-python_env_01-requirement",attribute="output_dir",content=text),keywords=("输出目录",)))
    query="项目【日常-python_env_01-requirement】的输出目录是什么，有哪些操作限制和适用范围？"
    hits=MemoryRetriever(store.db).search(scope,query,source="card",limit=30)
    assert hits[0].card_id=="target"
    full=MemoryRetriever(store.db).rank_cards(scope,query)
    assert [hit.card_id for hit in full[:30]]==[hit.card_id for hit in hits]
    assert len(full)==1


def test_exact_project_can_recall_experience_without_a_keyword_in_the_question(tmp_path):
    store=RuntimeStorage.open(tmp_path/"experience.db")
    scope=IdentityScope(user_id="u")
    text="项目Atlas只在隔离脚本验收一次。"
    store.memory.put(UserMemoryItem(card_id="experience",scope_key=scope.storage_key,kind="reusable_experience",keywords=("config_path",),
        payload=dict(subject="Atlas",applicability="Atlas隔离脚本找不到配置时",action="核对配置路径",outcome="配置读取通过",limitations="一次观察，仅本项目",outcome_status="success")))
    retriever=MemoryRetriever(store.db)
    assert retriever.recall(scope,"项目【Atlas】以前怎么处理？")[0].card_id=="experience"
    assert not retriever.recall(scope,"项目【Atlas2】以前怎么处理？")


def test_experience_display_summary_does_not_duplicate_the_model_input(tmp_path):
    from agent.core.memory.experience_rendering import experience_content
    store=RuntimeStorage.open(tmp_path/"render.db")
    scope=IdentityScope(user_id="u")
    fields=dict(applicability="本项目pytest在隔离虚拟环境缺少依赖时",action="核对项目解释器，再运行测试",
        outcome="本次测试通过",limitations="只验证一次，不修改全局依赖")
    content=experience_content(fields)
    store.memory.put(UserMemoryItem(card_id="render",scope_key=scope.storage_key,kind="reusable_experience",keywords=("pytest",),payload={**fields,"outcome_status":"success"}))
    hit=MemoryRetriever(store.db).recall(scope,"pytest怎么处理？")[0]
    assert hit.content.count(fields["applicability"])==1
    assert all(value in hit.content for value in fields.values())
