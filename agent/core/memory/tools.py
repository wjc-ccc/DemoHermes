"""面向模型的记忆搜索与按引用读取工具。

职责：校验工具参数、限制返回长度，将运行时 scope 交给 MemoryRetriever。
边界：不允许模型指定其他用户 scope；这里只暴露关键词检索，不写入卡片。
关联：Agent 注入调用身份，Memory 的公开接口检查来源权限并读取 SQLite/已登记文档。
"""
from __future__ import annotations
from agent.core.prompt.renderers import render_tool_result

import copy
from dataclasses import replace
from agent.types.memory.retrieval import MemoryRetrievalConfig
import json
import re
from dataclasses import asdict

from agent.types.memory.scope import is_identity_scope
from agent.core.tools.base import Tool
from agent.types.builtin_tools import MemorySearchToolPolicy, MemoryReadToolPolicy
from agent.types.tools import ActionContract, ToolCallResult, ToolInvocationContext, tool_output
from agent.types.action.execution import GateDecision
from agent.types.memory.scope import is_personal_scope
from .edit import MemoryEditor


class MemoryAdapter:
    """记忆模块自己的动作适配；通用工具执行模块不解释卡片和手册。"""
    def __init__(self, tool, memory):
        self.tool, self.memory = tool, memory

    def effective_args(self, arguments):
        values = dict(arguments)
        if self.tool.name == "memory_edit" and isinstance(values.get("card_id"), str):
            values["card_id"] = values["card_id"].strip().removeprefix("card:")
        return values

    def _card(self, context, identity):
        return self.memory._storage.memory.get(str(identity).removeprefix("card:"), scope_key=context.scope_key)

    def resource(self, arguments, context):
        if self.tool.name == "memory_edit":
            if arguments.get("operation", "").startswith("card_"):
                identity = str(arguments.get("card_id", "")).removeprefix("card:")
                card = self._card(context, identity)
                return "card:" + identity, str(card.revision) if card else None
            if context.memory_scope:
                current = self.memory._documents.read(context.memory_scope)
                return "manual:" + context.scope_key, current.disk_hash
        if self.tool.name == "memory_read" and str(arguments.get("reference", "")).startswith("card:"):
            reference = arguments["reference"]
            card = self._card(context, reference)
            return reference, str(card.revision) if card else None
        return None, None

    def invoke(self, arguments, context, *, idempotency_key):
        before = self.resource(arguments, context)
        result = self.tool.execute(dict(arguments), context=replace(context.invocation, idempotency_key=idempotency_key))
        # 整段读前后版本一致才补充 read 的版本；不把新版本盖到旧内容上。
        if (result.ok and result.output is not None and self.tool.name == "memory_read"
                and before[0] and before[1] and before == self.resource(arguments, context)):
            fields = {**result.output, "revision": int(before[1])}
            result = result.model_copy(update={"output": tool_output(render_tool_result(self.tool.name, fields), **fields)})
        return result

    def observations(self, result, arguments, context):
        if not result.ok or not isinstance(result.output, dict):
            return ()
        if self.tool.name == "memory_search":
            return tuple((hit["reference"], str(hit["revision"])) for hit in result.output.get("hits", ())
                         if str(hit.get("reference", "")).startswith("card:") and hit.get("revision") is not None)
        if self.tool.name == "memory_read" and result.output.get("revision") is not None:
            return ((result.output["reference"], str(result.output["revision"])),)
        if self.tool.name == "memory_edit" and arguments.get("operation") == "manual_get":
            return (("manual:" + context.scope_key, result.output["hash"]),)
        return ()

    def check_edit(self, arguments, context, *, replay=False, preliminary=False):
        if replay or preliminary:
            return GateDecision(verdict="accept", layer="pre")
        reason = self._edit_error(arguments, context)
        return GateDecision(verdict="block" if reason else "accept", layer="pre", reasons=(reason,) if reason else ())

    def _edit_error(self, arguments, context):
        operation = arguments.get("operation")
        if context.plan_id and operation != "manual_get" and not context.plan_source_verified:
            return "plan_requires_user_source"
        if not is_personal_scope(context.memory_scope) or not context.memory_scope.user_id or not context.actor_id:
            return "missing_memory_scope"
        if operation in {"card_update", "card_delete"}:
            item = self._card(context, arguments.get("card_id", ""))
            if item is None:
                return "resource_not_in_scope"
            if item.status.value not in {"active", "disabled"}:
                return "inactive_card"
            if "expected_revision" not in arguments:
                return "stale_precondition"
            if operation == "card_update":
                if item.kind.value != "reusable_experience" and "content" in arguments and not arguments["content"].strip():
                    return "missing_card_content"
                fields = ("applicability", "action", "outcome", "limitations", "outcome_status")
                if item.kind.value != "reusable_experience" and any(name in arguments for name in fields):
                    return "fact_fields_not_allowed"
        elif operation in {"manual_replace", "manual_restore"}:
            # 缺哈希或缺原因都不是版本过期。和真正的 stale_precondition 分开，避免模型改传 revision。
            if not arguments.get("expected_hash"):
                return "missing_expected_hash"
            if not str(arguments.get("reason") or "").strip():
                return "missing_manual_reason"
            if operation == "manual_restore" and "revision" not in arguments:
                return "missing_restore_revision"
            if operation == "manual_replace" and "content" not in arguments:
                return "missing_manual_content"
        return None


class MemorySearchTool(Tool):
    name = "memory_search"
    description = (
        "按关键词检索当前用户的记忆卡片、历史对话和原始资料。"
        "已知message/tool/card/document的ID时按主键精确查找，不依赖正文关键词。"
        "返回reference与read_offset；读取命中片段时原样传给memory_read的reference/offset，不拼接文件路径。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "maxLength": 512,
                      "description": "已知的完整引用、原始ID，或要查找的具体词语或短语"},
            "mode": {"type": "string", "enum": ["keyword"], "description": "目前仅支持关键词检索"},
            "source": {"type": "string", "enum": ["all", "card", "history", "raw"],
                       "description": "all 全部；card 记忆卡片；history 对话消息；raw 工具结果与已登记 Markdown"},
            "kind": {"type": "string", "enum": ["profile", "stable_preference",
                                                  "ongoing_fact", "reusable_experience"],
                         "description": "仅搜索指定类别的卡片；对 history/raw 无效"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            "offset": {"type": "integer", "minimum": 0},
            "source_message_ids": {"type": "array", "items": {"type": "string"},
                                   "minItems": 1, "maxItems": 50,
                                   "description": "可选：反查由这些原始消息提取的卡片，此时query可留空"},
        },
        "anyOf": [{"required": ["query"]}, {"required": ["source_message_ids"]}],
    }

    def __init__(self, memory) -> None:
        self.memory = memory
        self.action_contract = ActionContract(policy=MemorySearchToolPolicy.action_contract.policy,
                                              adapter=MemoryAdapter(self, memory))
        self.config = memory.config if isinstance(getattr(memory, "config", None), MemoryRetrievalConfig) else MemoryRetrievalConfig()
        self.parameters = copy.deepcopy(self.parameters)
        props = self.parameters["properties"]
        props["query"]["maxLength"] = self.config.query_chars
        props["limit"].update(maximum=self.config.max_search_limit if self.name == "memory_search" else self.config.max_read_limit,
            default=self.config.search_limit if self.name == "memory_search" else self.config.read_limit)
        if "source_message_ids" in props:
            props["source_message_ids"]["maxItems"] = self.config.source_message_limit

    def execute(self, arguments: dict, *, context: ToolInvocationContext) -> ToolCallResult:
        scope = context.memory_scope
        if not is_identity_scope(scope):
            return ToolCallResult(ok=False, error="缺少运行时 memory scope")
        if arguments.get("mode", "keyword") != "keyword":
            return ToolCallResult(ok=False, error="当前仅支持 keyword 检索")
        query = str(arguments.get("query") or "").strip()[:self.config.query_chars]
        source_ids = arguments.get("source_message_ids")
        if not query and source_ids is None:
            return ToolCallResult(ok=False, error="query 不能为空")
        try:
            requested_limit = int(arguments.get("limit", self.config.search_limit))
            offset = int(arguments.get("offset", 0))
            hits = self.memory.search(
                scope, query, source=str(arguments.get("source") or "all"),
                kind=arguments.get("kind"), limit=requested_limit,
                offset=offset,
                **({"source_message_ids": source_ids} if source_ids is not None else {}),
            )
        except (ValueError, TypeError) as exc:
            return ToolCallResult(ok=False, error=str(exc))
        visible: list[dict] = []
        for hit in hits:
            candidate = asdict(hit)
            candidate.pop("content", None)  # 完整卡片正文只能通过 memory_read 按需读取。
            candidate["title"] = candidate["title"][:self.config.result_title_chars]
            candidate["snippet"] = candidate["snippet"][:self.config.snippet_chars]
            candidate["matched_keywords"] = tuple(value[:self.config.keyword_chars] for value in candidate["matched_keywords"][:self.config.keyword_limit])
            candidate["evidence_refs"] = tuple(value[:self.config.evidence_ref_chars] for value in candidate["evidence_refs"][:self.config.evidence_ref_limit])
            visible.append(candidate)
        has_more = len(visible) < len(hits) or len(hits) >= max(1, min(requested_limit, self.config.max_search_limit))
        data = {"mode": "keyword", "query": query, "hits": visible,
                "next_offset": max(offset, 0) + len(visible) if has_more else None}
        return ToolCallResult(ok=True, output=tool_output(render_tool_result(self.name, data), **data))


class MemoryReadTool(Tool):
    name = "memory_read"
    description = (
        "按 memory_search 返回的引用读取记忆卡片、对话原文、工具结果或已登记 Markdown；"
        "卡片证据中的 manual:版本号 可读取历史 MEMORY.md。"
        "已知ID可直接读取，不必先搜索；原样复制引用，不把数据库ID当文件路径。"
        "长内容使用offset翻页，或用query定位正文关键词；只能读取当前用户范围内的资料。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "reference": {"type": "string", "description": "原样复制card:/message:/tool:/document:/manual:引用；唯一原始ID也可直接定位"},
            "query": {"type": "string", "maxLength": 512, "description": "可选：定位此原文中具体关键词附近的页面，避免只读取开头"},
            "offset": {"type": "integer", "minimum": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": 4000},
        },
        "required": ["reference"],
    }

    def __init__(self, memory) -> None:
        self.memory = memory
        self.action_contract = ActionContract(policy=MemoryReadToolPolicy.action_contract.policy,
                                              adapter=MemoryAdapter(self, memory))
        self.config = memory.config if isinstance(getattr(memory, "config", None), MemoryRetrievalConfig) else MemoryRetrievalConfig()
        self.parameters = copy.deepcopy(self.parameters)
        props = self.parameters["properties"]
        props["query"]["maxLength"] = self.config.query_chars
        props["limit"].update(maximum=self.config.max_search_limit if self.name == "memory_search" else self.config.max_read_limit,
            default=self.config.search_limit if self.name == "memory_search" else self.config.read_limit)
        if "source_message_ids" in props:
            props["source_message_ids"]["maxItems"] = self.config.source_message_limit

    def execute(self, arguments: dict, *, context: ToolInvocationContext) -> ToolCallResult:
        scope = context.memory_scope
        if not is_identity_scope(scope):
            return ToolCallResult(ok=False, error="缺少运行时 memory scope")
        reference = str(arguments.get("reference") or "")
        try:
            options = {"query": str(arguments["query"])[:self.config.query_chars]} if arguments.get("query") else {}
            page = self.memory.read(scope, reference,
                                       offset=int(arguments.get("offset", 0)),
                                       limit=int(arguments.get("limit", self.config.read_limit)), **options)
        except (ValueError, TypeError) as exc:
            return ToolCallResult(ok=False, error=str(exc))
        if page is None:
            return ToolCallResult(ok=False, error="引用不存在或当前用户无权读取")
        data = asdict(page)
        if page.card_revision is None:
            data.pop("card_revision")
        if options and not re.search(re.escape(options["query"]), data["content"], re.IGNORECASE):
            return ToolCallResult(ok=False, error="当前页面没有匹配 query，请调整查询或翻页。")
        return ToolCallResult(
            ok=True, output=tool_output(render_tool_result(self.name, data), **data),
            readback_reference=page.reference,
        )


class MemoryEditTool(Tool):
    name = MemoryEditor.name
    description = MemoryEditor.description
    parameters = MemoryEditor.parameters

    def __init__(self, memory):
        from agent.types.builtin_tools import MemoryEditToolPolicy
        self.memory = memory
        self.parameters = copy.deepcopy(memory._editor.parameters)
        adapter = MemoryAdapter(self, memory)
        self.action_contract = ActionContract(policy=MemoryEditToolPolicy.action_contract.policy,
            operations=MemoryEditToolPolicy.action_contract.operations, adapter=adapter,
            pre_guards=(adapter.check_edit,))

    def execute(self, arguments, *, context):
        return self.memory.edit(arguments, context=context)
