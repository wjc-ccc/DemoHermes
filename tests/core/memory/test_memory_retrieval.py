from __future__ import annotations
from agent.types.tools import ToolInvocationContext

from datetime import datetime, timedelta, timezone

from agent.core.storage.sqlite.markdown_documents import MarkdownDocuments
from agent.types.memory.items import UserMemoryItem, content_sha256
from agent.types.memory.categories import UserCardStatus
from agent.types.memory.layers import MemoryLayer
from agent.core.storage.sqlite.memory_retrieval import MemoryRetriever
from agent.types.memory.scope import IdentityScope
from agent.types.memory.items import CardSourceRefItem
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.core.memory.tools import MemoryReadTool, MemorySearchTool


def test_budgeted_read_pages_unicode_without_losing_original_or_offsets():
    from agent.types.memory.retrieval import MemoryReadPage
    original="中文🙂完整原文。"*600
    class Retriever:
        def read(self,scope,reference,offset=0,limit=2000):
            text=original[offset:offset+limit]
            return MemoryReadPage(reference=reference,source="message",content=text,offset=offset,
                                  next_offset=offset+len(text) if offset+len(text)<len(original) else None,
                                  total_chars=len(original))
    tool=MemoryReadTool(Retriever())
    context=ToolInvocationContext(memory_scope=IdentityScope(user_id="u1"))
    parts,offset=[],0
    while True:
        result=tool.execute({"reference":"message:source","offset":offset,"limit":4000},context=context)
        assert result.ok and len(result.output["content"]) <= 4000
        assert result.output["offset"]==offset and result.output["total_chars"]==len(original)
        parts.append(result.output["content"])
        offset=result.output["next_offset"]
        if offset is None:
            break
        assert offset==sum(len(part) for part in parts)
    assert "".join(parts)==original


def test_search_results_respect_current_budget_and_keep_next_page_reference():
    from agent.types.memory.retrieval import MemorySearchHit
    class Retriever:
        def search(self,scope,query,**kwargs):
            return tuple(MemorySearchHit(reference=f"message:{i}",source="history",title="历史记录",
                snippet="中文历史摘要"*35,matched_keywords=(),evidence_refs=(),score=1,created_at=1)
                for i in range(20))
    result=MemorySearchTool(Retriever()).execute({"query":"记录","limit":20},
        context=ToolInvocationContext(memory_scope=IdentityScope(user_id="u1")))
    assert result.ok
    assert result.output["next_offset"]==len(result.output["hits"])
    assert len(result.output["hits"]) == 20


def test_deadline_is_preserved_in_business_body_not_display_fields(tmp_path):
    storage=RuntimeStorage.open(tmp_path/"agent.db");scope=IdentityScope(user_id="u1")
    item=_card(scope,"bounded","Atlas约定只适用于2026年10月3日前",kind="ongoing_fact")
    storage.memory.put(item)
    assert "2026年10月3日" in storage.memory.get("bounded").payload["content"]


def _card(scope, identity, content, *, kind="reusable_experience", status=UserCardStatus.ACTIVE,
          expires=None, evidence=()):
    payload=dict(applicability="在Windows项目中运行pytest",action="先激活虚拟环境",outcome="本次测试成功",limitations="只验证过当前项目",outcome_status="success") if kind=="reusable_experience" else dict(subject="assistant",attribute=identity,content=content)
    return UserMemoryItem(card_id=identity,kind=kind,scope_key=scope.storage_key,payload=payload,
        slot_key=None if kind=="reusable_experience" else f"{kind}:assistant:{identity}",
        status=status,keywords=("pytest","Windows","虚拟环境") if kind=="reusable_experience" else ("中文",),source_refs=evidence)


def test_recall_only_relevant_active_experience_with_budget_and_scope(tmp_path):
    storage = RuntimeStorage.open(tmp_path / "agent.db")
    user = IdentityScope(tenant_id="cli", user_id="u1")
    other = IdentityScope(tenant_id="cli", user_id="u2")
    storage.memory.put(_card(user, "experience", "Windows pytest 虚拟环境经验"))
    storage.memory.put(_card(user, "preference", "用户喜欢中文", kind="stable_preference"))
    storage.memory.put(_card(user, "quarantined", "pytest 隔离经验", status=UserCardStatus.DISABLED))
    storage.memory.put(_card(user, "expired", "pytest 过期经验",
                             status=UserCardStatus.SUPERSEDED))
    storage.memory.put(_card(other, "foreign", "pytest 别人经验"))
    retriever = MemoryRetriever(storage.db)

    hits = retriever.recall(user, "Windows 下如何运行 pytest？")
    assert [hit.reference for hit in hits] == ["card:experience"]
    assert "Windows项目" in hits[0].content.replace(" ","") and "证据" not in hits[0].content
    assert retriever.recall(user, "Windows项目的pytest怎么运行？")[0].reference == "card:experience"
    assert retriever.recall(user, "我今天想写周报") == ()
    assert retriever.recall(IdentityScope(tenant_id="cli:chat:group"), "pytest") == ()


def test_search_and_read_are_scope_bound_and_page_raw_sources(tmp_path):
    storage = RuntimeStorage.open(tmp_path / "agent.db")
    user = IdentityScope(tenant_id="cli", user_id="u1")
    other = IdentityScope(tenant_id="cli", user_id="u2")
    storage.memory.put(_card(user, "experience", "pytest 已验证经验",
                             evidence=(CardSourceRefItem(source_type="message", source_id="message-1"),)))
    session = storage.sessions.get_or_create("slot", scope=user, channel="cli", author_id="u1")
    with storage.db.write() as conn:
        conn.execute(
            "INSERT INTO messages (message_id,session_id,turn_id,seq_id,role,content_text,"
            "source_type,created_at) VALUES (?,?,?,?,?,?,?,?)",
            ("message-1", session.session_id, None, 0, "user", "pytest 原始问题和详细上下文",
             "user_authored", 1000),
        )
        conn.execute(
            "INSERT INTO tool_calls (tool_call_id,session_id,tool_name,status,created_at,result_json) "
            "VALUES (?,?,?,?,?,?)",
            ("tool-1", session.session_id, "bash", "success", 2000, '{"text":"pytest 收集到 42 个测试"}'),
        )
    memory_root = tmp_path / "memory"
    path = memory_root / user.storage_key / "MEMORY.md"
    path.parent.mkdir(parents=True)
    path.write_text("# 手册\npytest 项目约定", encoding="utf-8")
    snapshot = MarkdownDocuments(memory_root).read(user).snapshot
    document_id = storage.documents.register(snapshot)
    outside = tmp_path / "outside.md"
    outside.write_text("pytest 私有文件", encoding="utf-8")
    outside_id = storage.documents.register(
        snapshot.model_copy(update={"path": str(outside), "content": "pytest 私有文件"}))
    retriever = MemoryRetriever(storage.db, document_root=memory_root)

    card_hits = retriever.search(user, "pytest", source="card")
    assert [h.reference for h in card_hits] == ["card:experience"]
    assert card_hits[0].evidence_refs == ("message:message-1",)
    assert [h.reference for h in retriever.search(user, "pytest", source="history")] == ["message:message-1"]
    raw_refs = {h.reference for h in retriever.search(user, "pytest", source="raw")}
    assert raw_refs == {"tool:tool-1", f"document:{document_id}"}
    assert retriever.read(user, f"document:{outside_id}") is None
    page = retriever.read(user, "message:message-1", limit=6)
    assert page.content == "pytest" and page.next_offset == 6
    assert retriever.read(user, "message:message-1", offset=page.next_offset).content.startswith(" 原始问题")
    assert "42 个测试" in retriever.read(user, "tool:tool-1").content
    assert "项目约定" in retriever.read(user, f"document:{document_id}").content
    for reference in ("card:experience", "message:message-1", "tool:tool-1", f"document:{document_id}"):
        assert retriever.read(other, reference) is None
    assert retriever.search(other, "pytest") == ()

    assert (card_hits[0].card_id, card_hits[0].revision) == ("experience", 1)
    with storage.db.write() as conn:
        conn.execute(
            "INSERT INTO tool_calls (tool_call_id,session_id,tool_name,status,created_at,result_json) "
            "VALUES (?,?,?,?,?,?)",
            ("tool-memory", session.session_id, "memory_search", "success", 3000, '{"text":"pytest 旧检索结果"}'),
        )
    assert "tool:tool-memory" not in {h.reference for h in retriever.search(user, "pytest", source="raw")}

    search_tool, read_tool = MemorySearchTool(retriever), MemoryReadTool(retriever)
    assert search_tool.execute({"query": "pytest"}, context=ToolInvocationContext()).ok is False
    assert search_tool.execute({"query": "pytest", "mode": "semantic"}, context=ToolInvocationContext(memory_scope=user)).ok is False
    result = search_tool.execute({"query": "pytest", "source": "history"}, context=ToolInvocationContext(memory_scope=user))
    assert result.ok and result.output["hits"][0]["reference"] == "message:message-1"
    assert read_tool.execute({"reference": "message:message-1"}, context=ToolInvocationContext(memory_scope=other)).ok is False
