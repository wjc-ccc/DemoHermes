"""解释排名、来源反查都不产生曝光，真正反馈只改变相关候选的选择。"""
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.core.storage.sqlite.memory_retrieval import MemoryRetriever
from agent.core.memory.tools import MemorySearchTool
from agent.types.tools import ToolInvocationContext
from agent.types.memory.scope import IdentityScope
from tests.memory.minimal_fixtures import card,reflection


def test_explain_matches_selection_without_creating_exposure(tmp_path):
    storage=RuntimeStorage.open(tmp_path/"agent.db");scope=IdentityScope(user_id="alice")
    new=card(storage,scope);positive=card(storage,scope)
    for _ in range(5): reflection(storage,scope,positive)
    retrieval=MemoryRetriever(storage.db,memory_jobs=storage.memory_jobs)
    jobs=storage.memory_jobs.list()
    explain=retrieval.explain_recall(scope,"Atlas pytest",limit=1)
    assert explain["selected_ids"]==[h.card_id for h in retrieval.recall(scope,"Atlas pytest",limit=1)]==[positive.card_id]
    assert jobs==storage.memory_jobs.list() and storage.memory.get(new.card_id).used_count==0


def test_source_reverse_lookup_is_scoped_and_disabled_is_searchable(tmp_path):
    storage=RuntimeStorage.open(tmp_path/"agent.db");scope=IdentityScope(user_id="alice")
    own=card(storage,scope,source="m1")
    storage.memory.put(own.model_copy(update={"status":"disabled"}),expected_revision=1)
    card(storage,IdentityScope(user_id="bob"),source="m1")
    result=MemorySearchTool(MemoryRetriever(storage.db)).execute({"source_message_ids":["m1"]},context=ToolInvocationContext(memory_scope=scope))
    assert result.ok and [hit["card_id"] for hit in result.output["hits"]]==[own.card_id]
    assert not MemoryRetriever(storage.db).recall(scope,"pytest")
