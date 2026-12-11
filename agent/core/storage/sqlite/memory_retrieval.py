"""SQLite 记忆检索实现：原检索排序、作用域与分页规则保持。"""
from __future__ import annotations
import hashlib
import json
import re
from pathlib import Path
from typing import Callable, Iterable
from agent.types.memory.items import UserMemoryItem
from agent.types.memory.scope import IdentityScope, is_identity_scope, is_personal_scope
from agent.types.memory.layers import MemoryLayer
from agent.types.memory.retrieval import MemoryReadPage, MemorySearchHit
from agent.types.memory.document import MemoryManualError
from agent.core.memory.experience_rendering import card_text,card_maturity,card_references
from agent.types.memory.context_loader import MemoryContextConfig
from agent.types.memory.experience import MemoryExperienceConfig
from agent.core.storage.sqlite.markdown_documents import MarkdownDocuments
from agent.core.memory.retrieval_terms import _normal, _terms, _contains, _specific_keyword, _timestamp, _excerpt, _allowed_document_scopes, _evidence_refs
from agent.core.memory.retrieval_terms import _entity_match
from agent.core.memory.memory_bm25 import MemoryBM25
from agent.types.memory.retrieval import MemoryRetrievalConfig
from .memory_jobs import SqliteMemoryJobs
from .document_registry import DOCUMENT_TYPES, DOCUMENT_LAYERS


class MemoryRetriever:
    """只读检索；每次操作都由调用方提供可信的 IdentityScope。"""

    def __init__(self, database, *, document_root: str | Path | None = None,
                 allowed_document_paths: Iterable[str | Path] = (), documents: MarkdownDocuments | None = None,
                 now_ms: Callable[[], int] | None = None,
                 experience_config: MemoryExperienceConfig | None = None, memory_jobs=None,
                 config: MemoryRetrievalConfig | None = None, context_config: MemoryContextConfig | None = None) -> None:
        self.config = config or MemoryRetrievalConfig()
        self.context_config = context_config or MemoryContextConfig()
        self._index = MemoryBM25(config=self.config)
        self.db = database
        self._clock = now_ms
        self._jobs=memory_jobs or SqliteMemoryJobs(database,config=experience_config)
        self._experience_config = experience_config or MemoryExperienceConfig()
        self.document_root = Path(document_root).resolve() if document_root else None
        self.allowed_document_paths = frozenset(Path(path).resolve() for path in allowed_document_paths)
        self._documents = documents or MarkdownDocuments(self.document_root or Path.cwd(), database,
            policy_paths=self.allowed_document_paths, project_paths=self.allowed_document_paths)

    def recall(self, scope: IdentityScope, query: str, *, limit: int | None = None) -> tuple[MemorySearchHit, ...]:
        limit = self.context_config.experience_limit if limit is None else limit
        return self._recall(scope, query, limit=limit)[0]

    def explain_recall(self, scope: IdentityScope, query: str, *, limit: int | None = None) -> dict:
        """只读返回同一正式召回路径的计分与排除原因，不创建曝光或修改计数。"""
        limit = self.context_config.experience_limit if limit is None else limit
        hits, candidates = self._recall(scope, query, limit=limit)
        return {"query": query, "requested_k": limit, "actual_k": len(hits),
                "effective_limit": max(limit, 0),
                "selected_ids": [hit.card_id for hit in hits], "candidates": candidates}

    def recall_with_trace(self, scope, query, *, limit=None):
        limit = self.context_config.experience_limit if limit is None else limit
        hits, candidates = self._recall(scope, query, limit=limit)
        return hits, candidates, _terms(query, config=self.config)

    def _recall(self,scope,query,*,limit):
        self._require_scope(scope)
        if not is_personal_scope(scope) or not query.strip() or limit<=0: return (),[]
        config=self._experience_config
        cards=list(self._cards(scope,kind='reusable_experience'))
        query_terms = _terms(query, config=self.config)
        base={card.card_id:score for card,score in self._index.rank(cards,query)}
        rows=[];explanations=[]
        with self.db.read() as conn:
            for card in cards:
                card_terms = set(_terms(" ".join((*card.keywords, *card.payload.values())), config=self.config))
                maturity=card_maturity(card,config.maturity_prior)
                unused=self._jobs.unused_count(card,conn=conn)
                multiplier=(1+config.maturity_weight*maturity) if config.enabled else 1
                unused_multiplier=config.unused_weight if config.enabled and unused>=config.unused_threshold and not card.helpful_count else 1
                score=base.get(card.card_id,0)*multiplier*unused_multiplier
                reason='recall_disabled' if card.status.value!='active' else 'no_keyword_match' if card.card_id not in base else None
                row=dict(card_id=card.card_id,revision=card.revision,content=card_text(card),content_origin='execution_snapshot',base_score=base.get(card.card_id,0),maturity=maturity,
                    maturity_multiplier=multiplier,unused_count=unused,unused_multiplier=unused_multiplier,score=score,
                    matched_entity=_entity_match(card,query),matched_keywords=[k for k in card.keywords if _contains(query,k)],
                    matched_terms=[term for term in query_terms if term in card_terms],
                    rank=None,selection_rank=None,selected=False,exclusion_reason=reason,
                    **{k:getattr(card,k) for k in ('used_count','judge_count','effective_count','helpful_count','harmful_count')})
                explanations.append(row)
                if reason is None: rows.append((card,row))
        rows.sort(key=lambda pair:(not pair[1]['matched_entity'],-pair[1]['score'],pair[0].used_count,-_timestamp(pair[0].updated_at),pair[0].card_id))
        hits=[]
        for index,(card,row) in enumerate(rows,1):
            row.update(rank=index,selection_rank=index)
            if len(hits)>=limit: row['exclusion_reason']='limit';continue
            content=self._experience_text(card)
            reason='BM25项目匹配' if row['matched_entity'] else 'BM25关键词与正文匹配'
            row['selected']=True
            hits.append(self._card_hit(card,score=row['score'],query=query,content=content,reason=reason))
        return tuple(hits),sorted(explanations,key=lambda r:(r['rank'] is None,r['rank'] or 0,r['card_id']))


    def search(self, scope: IdentityScope, query: str, *, source: str = "all",
               kind: str | None = None, limit: int | None = None,
               offset: int = 0, source_message_ids: Iterable[str] | None = None) -> tuple[MemorySearchHit, ...]:
        self._require_scope(scope)
        if source not in {"all", "card", "history", "raw"}:
            raise ValueError("source 必须为 all/card/history/raw")
        if kind not in {None, "profile", "stable_preference", "ongoing_fact", "reusable_experience"}:
            raise ValueError("未知记忆卡片类别")
        limit = self.config.search_limit if limit is None else limit
        limit = max(1, min(limit, self.config.max_search_limit))
        offset = max(0, offset)
        query = query.strip()[:self.config.query_chars]
        if source_message_ids is not None:
            if (not isinstance(source_message_ids, (list, tuple)) or not source_message_ids
                    or len(source_message_ids) > self.config.source_message_limit
                    or any(not isinstance(value, str) or not value or len(value) > self.config.reference_chars
                           for value in source_message_ids)):
                raise ValueError(f"source_message_ids 必须是1到{self.config.source_message_limit}个有效消息ID")
            if source not in {"all", "card"}:
                raise ValueError("来源消息反查只适用于卡片")
            return self._search_cards_by_source(scope, query, tuple(dict.fromkeys(source_message_ids)),
                                                kind, limit, offset)
        references = self._known_references(scope, query)
        if references or query.partition(":")[0] in {"card", "message", "tool", "document", "manual"}:
            hits = []
            for reference in references:
                page = self.read(scope, reference, limit=self.config.snippet_chars)
                if page is None or source not in {"all", page.source}:
                    continue
                item = None
                if page.source == "card":
                    from agent.core.storage.sqlite.memory_store import read_user_memory
                    with self.db.read() as conn:
                        item = read_user_memory(conn, reference.partition(":")[2], scope_key=scope.storage_key)
                    if kind and item.kind.value != kind:
                        continue
                hits.append(MemorySearchHit(reference=reference, source=page.source,
                    title=(item.payload.get("subject") or card_text(item)[:self.config.title_chars]) if item else reference, snippet=page.content,
                    matched_keywords=(query,), evidence_refs=_evidence_refs(item) if item else (),
                    score=self.config.exact_match_score, created_at=0.0, match_reason="按ID精确命中",
                    kind=item.kind.value if item else None, card_id=item.card_id if item else None,
                    revision=item.revision if item else None))
            self._trace_search(hits, (), offset, limit)
            return tuple(hits[max(offset, 0):max(offset, 0) + max(1, min(limit, self.config.max_search_limit))])
        terms = _terms(query, config=self.config)
        if not terms:
            return ()
        results: list[MemorySearchHit] = []
        if source in {"all", "card"}:
            results.extend(self._search_cards(scope, query, terms, kind))
        if source in {"all", "history"}:
            results.extend(self._search_messages(scope, terms))
        if source in {"all", "raw"}:
            results.extend(self._search_tools(scope, terms))
            results.extend(self._search_documents(scope, terms))
        results.sort(key=lambda hit: (hit.source != "card", hit.match_reason != "BM25项目匹配", -hit.score, -hit.created_at, hit.reference))
        self._trace_search(results, terms, offset, limit)
        return tuple(results[max(offset, 0):max(offset, 0) + max(1, min(limit, self.config.max_search_limit))])

    def _trace_search(self, results, terms, offset, limit):
        from agent.core.memory.memory_trace import trace_data
        start=max(0,offset); end=start+max(1,min(limit,self.config.max_search_limit))
        trace_data(terms=list(terms),candidates=[dict(source_ref=hit.reference,
            source_version=str(hit.revision) if hit.revision is not None else None,
            content=hit.content or hit.snippet,content_origin='execution_snapshot' if hit.content else 'search_excerpt',
            rank=index+1,score=hit.score,matched_keywords=list(hit.matched_keywords),
            selected=start<=index<end,exclusion_reason=None if start<=index<end else 'pagination',
            match_reason=hit.match_reason) for index,hit in enumerate(results)])

    def rank_cards(self,scope,query,*,kind=None):
        self._require_scope(scope)
        return tuple(self._search_cards(scope,query,_terms(query, config=self.config),kind))

    def _search_cards_by_source(self,scope,query,identities,kind,limit,offset):
        from .memory_store import query_user_memories
        marks=','.join('?' for _ in identities)
        where="scope_key=? AND status IN ('active','disabled') AND EXISTS (SELECT 1 FROM json_each(source_refs_json) r WHERE json_extract(r.value,'$.source_type')='message' AND json_extract(r.value,'$.source_id') IN ("+marks+"))"
        args=[scope.storage_key,*identities]
        if kind: where+=' AND kind=?';args.append(kind)
        with self.db.read() as conn: cards=query_user_memories(conn,where,tuple(args))
        if query: cards=[c for c,_ in self._index.rank(cards,query)]
        hits=tuple(self._card_hit(card,score=1,query=query) for card in cards)
        self._trace_search(hits,_terms(query, config=self.config),offset,limit)
        return hits[offset:offset+limit]

    def read(self, scope: IdentityScope, reference: str, *, offset: int = 0,
             limit: int | None = None, query: str | None = None) -> MemoryReadPage | None:
        self._require_scope(scope)
        limit = self.config.read_limit if limit is None else limit
        reference = reference.strip()
        prefix, separator, identity = reference.partition(":")
        if prefix not in {"card", "message", "tool", "document", "manual"}:
            references = self._known_references(scope, reference)
            pages = [self.read(scope, ref, offset=offset, limit=limit) for ref in references]
            pages = [page for page in pages if page is not None]
            if len(pages) > 1:
                raise ValueError("ID对应多类记录，请使用明确引用：" + "、".join(p.reference for p in pages))
            if not pages:
                return None
            return self.read(scope, pages[0].reference, offset=offset, limit=limit, query=query) if query else pages[0]
        if not separator or not identity or len(identity) > self.config.reference_chars:
            return None
        context: tuple[dict, ...] = ()
        card_revision = None
        if prefix == "card":
            from agent.core.storage.sqlite.memory_store import read_user_memory
            with self.db.read() as conn:
                item = read_user_memory(conn, identity, scope_key=scope.storage_key)
            if item is None or item.status.value not in ('active','disabled'):
                return None
            from agent.core.prompt.renderers import render_card
            body = render_card(item)
            source = "card"
            card_revision = item.revision
        elif prefix == "message":
            with self.db.read() as conn:
                row = conn.execute(
                    "SELECT m.session_id,m.seq_id,m.role,m.content_text,m.source_type "
                    "FROM messages m JOIN sessions s ON s.session_id=m.session_id "
                    "WHERE m.message_id=? AND s.scope_key=? AND m.role IN ('user','assistant','tool')",
                    (identity, scope.storage_key),
                ).fetchone()
                if not row:
                    return None
                neighbors = conn.execute(
                    "SELECT message_id,role,content_text FROM messages WHERE session_id=? "
                    "AND seq_id BETWEEN ? AND ? AND role IN ('user','assistant') "
                    "ORDER BY seq_id", (row[0], row[1] - 1, row[1] + 1),
                ).fetchall()
            body = row[3]
            context = tuple({"reference": f"message:{mid}", "role": role,
                             "snippet": _excerpt(text, (), limit=self.config.neighbor_snippet_chars)}
                            for mid, role, text in neighbors if mid != identity)
            source = "raw" if row[2] == "tool" else "history"
        elif prefix == "tool":
            with self.db.read() as conn:
                row = conn.execute(
                    "SELECT c.error_text,c.result_json FROM tool_calls c JOIN sessions s "
                    "ON s.session_id=c.session_id WHERE c.tool_call_id=? AND s.scope_key=?",
                    (identity, scope.storage_key),
                ).fetchone()
            if not row:
                return None
            body = self._tool_content(*row)
            source = "raw"
        elif prefix == "document":
            row = self._document(scope, identity)
            if not row:
                return None
            body = self._registered_content(scope, row[1], row[2], row[3])
            if body is None:
                return None
            actual_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
            if actual_hash != row[3]:
                context = ({"notice": "文档内容已改变；返回当前文件内容，注册时版本已过期"},)
            source = "raw"
        elif prefix == "manual":
            try:
                revision = int(identity)
            except ValueError:
                return None
            if revision < 1 or not is_personal_scope(scope):
                return None
            try:
                body = self._documents.read_revision(scope, revision)
            except MemoryManualError:
                return None
            if body is None:
                return None
            source = "raw"
        else:
            return None
        offset, limit = max(0, offset), max(1, min(limit, self.config.max_read_limit))
        if query:
            match = re.search(re.escape(query), body[offset:], re.IGNORECASE)
            if match is None:
                raise ValueError("当前引用在指定offset之后没有匹配内容")
            offset = max(offset, offset + match.start() - min(self.config.read_leading_chars, limit // self.config.read_leading_divisor))
        end = min(len(body), offset + limit)
        return MemoryReadPage(reference=reference, source=source, content=body[offset:end],
                              offset=offset, next_offset=end if end < len(body) else None,
                              total_chars=len(body), context=context, card_revision=card_revision)

    def _known_references(self, scope: IdentityScope, identity: str) -> tuple[str, ...]:
        """只按主键定位，不能把ID是否出现在正文中当成存在性判断。"""
        prefix, separator, value = identity.partition(":")
        if separator and prefix in {"card", "message", "tool", "document", "manual"}:
            return (identity,) if value else ()
        if not identity or len(identity) > self.config.reference_chars:
            return ()
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT 'message:'||m.message_id FROM messages m JOIN sessions s ON s.session_id=m.session_id "
                "WHERE m.message_id=? AND s.scope_key=? AND m.role IN ('user','assistant','tool') "
                "UNION ALL SELECT 'tool:'||t.tool_call_id FROM tool_calls t JOIN sessions s ON s.session_id=t.session_id "
                "WHERE t.tool_call_id=? AND s.scope_key=? "
                "UNION ALL SELECT 'card:'||card_id FROM memory_cards WHERE card_id=? AND scope_key=?",
                (identity, scope.storage_key, identity, scope.storage_key, identity, scope.storage_key),
            ).fetchall()
        result = [row[0] for row in rows]
        if self._document(scope, identity):
            result.append("document:" + identity)
        return tuple(result)

    @staticmethod
    def _read_offset(content: str, terms: tuple[str, ...]) -> int:
        for term in sorted(terms, key=len, reverse=True):
            match = re.search(re.escape(term), content, re.IGNORECASE)
            if match:
                return match.start()
        return 0

    @staticmethod
    def _require_scope(scope: IdentityScope) -> None:
        if not is_identity_scope(scope):
            raise ValueError("缺少运行时 memory scope")

    def _now_ms(self) -> int:
        from agent.core.storage.sqlite.codec import milliseconds
        return self._clock() if self._clock is not None else milliseconds()

    def _cards(self,scope,*,kind=None):
        from .memory_store import query_user_memories
        where="scope_key=? AND status IN ('active','disabled')";args=[scope.storage_key]
        if kind: where+=' AND kind=?';args.append(kind)
        with self.db.read() as conn: return query_user_memories(conn,where,tuple(args))

    @staticmethod
    def _experience_text(item):
        from agent.core.prompt.renderers import render_card
        return render_card(item)

    def _search_cards(self,scope,query,terms,kind):
        return [self._card_hit(card,score=score,query=query,reason='BM25项目匹配' if _entity_match(card,query) else 'BM25关键词与正文匹配') for card,score in self._index.rank(list(self._cards(scope,kind=kind)),query)]

    def _card_hit(self, item,*,score,query,content=None,reason='BM25关键词与正文匹配'):
        text=card_text(item)
        return MemorySearchHit(reference='card:'+item.card_id,source='card',title=item.payload.get('subject') or text[:self.config.title_chars],
            snippet=_excerpt(text,_terms(query, config=self.config), limit=self.config.snippet_chars, leading_chars=self.config.snippet_leading_chars),matched_keywords=tuple(k for k in item.keywords if _contains(query,k)),
            evidence_refs=card_references(item),score=float(score),created_at=_timestamp(item.updated_at),kind=item.kind.value,
            content=content,match_reason=reason,card_id=item.card_id,revision=item.revision)

    def _search_messages(self, scope, terms):
        where = " OR ".join("instr(py_casefold(m.content_text),?)>0" for _ in terms)
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT m.message_id,m.role,m.content_text,m.created_at FROM messages m "
                "JOIN sessions s ON s.session_id=m.session_id WHERE s.scope_key=? "
                "AND m.role IN ('user','assistant') AND (" + where + ")",
                (scope.storage_key, *terms),
            ).fetchall()
        hits = []
        for identity, role, content, created_at in rows:
            matches = tuple(term for term in terms if _contains(content, term))
            if not matches:
                continue
            hits.append(MemorySearchHit(
                reference=f"message:{identity}", source="history",
                title="用户消息" if role == "user" else "助手回复",
                snippet=_excerpt(content, matches, limit=self.config.snippet_chars, leading_chars=self.config.snippet_leading_chars), read_offset=self._read_offset(content, matches), matched_keywords=matches, evidence_refs=(),
                score=float(len(matches) * self.config.history_match_weight), created_at=created_at / 1000,
                match_reason="对话原文命中",
            ))
        return hits

    def _search_tools(self, scope, terms):
        pieces = ("c.error_text", "c.arguments_json", "c.result_json")
        where = " OR ".join(
            "(" + " OR ".join(f"instr(py_casefold(COALESCE({piece},'')),?)>0" for piece in pieces) + ")"
            for _ in terms
        )
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT c.tool_call_id,c.tool_name,c.error_text,c.result_json,c.created_at "
                "FROM tool_calls c JOIN sessions s ON s.session_id=c.session_id WHERE s.scope_key=? "
                "AND c.tool_name NOT LIKE 'memory\\_%' ESCAPE '\\' AND (" + where + ")",
                (scope.storage_key, *[term for term in terms for _ in pieces]),
            ).fetchall()
        hits = []
        for identity, name, error_text, result_json, created_at in rows:
            content = self._tool_content(error_text, result_json)
            matches = tuple(term for term in terms if _contains(content, term))
            if not matches:
                continue
            hits.append(MemorySearchHit(
                reference=f"tool:{identity}", source="raw", title=f"工具输出：{name}",
                snippet=_excerpt(content, matches, limit=self.config.snippet_chars, leading_chars=self.config.snippet_leading_chars), read_offset=self._read_offset(content, matches), matched_keywords=matches, evidence_refs=(),
                score=float(len(matches) * self.config.history_match_weight), created_at=created_at / 1000,
                match_reason="工具原文命中",
            ))
        return hits

    @staticmethod
    def _tool_content(error_text, result_json) -> str:
        parsed = json.loads(result_json) if isinstance(result_json, str) and result_json else result_json
        if isinstance(parsed, dict) and parsed.get("text"):
            return str(parsed["text"])
        if error_text:
            return str(error_text)
        if not isinstance(parsed, dict):
            return ""
        from agent.core.prompt.renderers import _fields
        return "\n".join(_fields({key: value for key, value in parsed.items() if key != "text"}))

    def _document(self, scope: IdentityScope, identity: str):
        clauses = ["(type=? AND scope_key=?)" for _ in _allowed_document_scopes(scope)]
        values = [value for layer, key in _allowed_document_scopes(scope) for value in (DOCUMENT_TYPES[layer], key)]
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT document_id,type,path,content_hash,last_loaded_at FROM memory_documents WHERE document_id=? AND (" +
                " OR ".join(clauses) + ")", (identity, *values),
            ).fetchone()
        if not row or not row[2] or row[1] not in DOCUMENT_LAYERS:
            return None
        row = (row[0], DOCUMENT_LAYERS[row[1]], *row[2:])
        return row if self._document_path_allowed(scope, row[1], row[2]) else None

    def _document_path_allowed(self, scope: IdentityScope, layer: str, path: str) -> bool:
        resolved = Path(path).resolve()
        if layer == "user":
            return self.document_root is not None and resolved.is_relative_to(
                self.document_root / scope.storage_key)
        return resolved in self.allowed_document_paths

    def _registered_content(self, scope: IdentityScope, layer: str, path: str,
                            registered_hash: str) -> str | None:
        try:
            return self._documents.read(scope, MemoryLayer(layer), path, persist=False).snapshot.content
        except (OSError, UnicodeError, ValueError):
            return None

    def _search_documents(self, scope, terms):
        clauses = ["(type=? AND scope_key=?)" for _ in _allowed_document_scopes(scope)]
        values = [value for layer, key in _allowed_document_scopes(scope) for value in (DOCUMENT_TYPES[layer], key)]
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT document_id,type,path,content_hash,last_loaded_at FROM memory_documents WHERE " + " OR ".join(clauses),
                tuple(values),
            ).fetchall()
        hits = []
        for identity, kind, path, content_hash, loaded_at in rows:
            layer = DOCUMENT_LAYERS.get(kind)
            if not path or layer is None:
                continue
            if not self._document_path_allowed(scope, layer, path):
                continue
            content = self._registered_content(scope, layer, path, content_hash)
            if content is None:
                continue
            matches = tuple(term for term in terms if _contains(content, term))
            if not matches:
                continue
            hits.append(MemorySearchHit(
                reference=f"document:{identity}", source="raw", title=Path(path).name,
                snippet=_excerpt(content, matches, limit=self.config.snippet_chars, leading_chars=self.config.snippet_leading_chars), read_offset=self._read_offset(content, matches), matched_keywords=matches, evidence_refs=(),
                score=float(len(matches)), created_at=loaded_at / 1000 if loaded_at is not None else 0.0,
                match_reason="已登记 Markdown 命中",
            ))
        return hits
