"""面向模型的卡片修改与个人手册编辑工具。

职责：校验操作参数和运行时 scope；卡片修改暂存，手册修改交给受约束编辑器。
边界：不直接决定后台提炼内容；卡片暂存结果须由 SessionStore 随轮次提交。
关联：Agent 注入当前用户消息 ID，Memory 的编辑接口与 MarkdownDocuments 执行写入。
"""
from __future__ import annotations

import json
import copy

from agent.types.memory.document import MarkdownRevisionConflictError
from agent.types.memory.document import MemoryManualError
from agent.core.storage.sqlite.markdown_documents import MarkdownDocuments
from agent.types.memory.scope import IdentityScope, is_personal_scope
from agent.core.storage.sqlite.memory_store import SqliteMemoryStore
from agent.types.tools import ToolCallResult, ToolInvocationContext, tool_output
from agent.types.memory.mutation import MemoryMutationItem


_EXPERIENCE_FIELDS = ("applicability", "action", "outcome", "limitations", "outcome_status")


class MemoryEditor:
    name = "memory_edit"
    description = (
        "更正、删除当前用户已有的记忆卡片，或读取、替换、恢复当前用户的 MEMORY.md。"
        "不能新建卡片：用户陈述的新信息由后台自动提炼，无需调用本工具。"
        "仅询问已记录信息、比较历史值、请你回忆或总结时，只检索读取，不执行 card_update/card_delete。"
        "card_update/card_delete 先用 memory_search 找到卡片，card_id 与 expected_revision "
        "取自命中结果；事实卡修改正文和关键词；经验卡修改结构化经验字段。"
        "卡片修改在本轮对话正常完成时一起落库；完成后才能确认已更正或删除。"
        "替换 MEMORY.md 时，先在同一轮调用 manual_get；manual_replace 必须同时提交 content、"
        "该次返回的 hash 作为 expected_hash，以及非空 reason。"
        "revision 只用于 manual_restore，不能代替 expected_hash。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "operation": {"type": "string", "enum": [
                "card_update", "card_delete", "manual_get", "manual_replace", "manual_restore"
            ]},
            "card_id": {"type": "string"},
            "content": {"type": "string", "description": "单一、可独立更正的事实；姓名、产品名和数字必须能在当前消息或证据原文中找到"},
            "keywords": {"type": "array", "items": {"type": "string"}, "maxItems": 8},
            "applicability": {"type": "string"},
            "action": {"type": "string"},
            "outcome": {"type": "string"},
            "limitations": {"type": "string"},
            "outcome_status": {"type": "string", "enum": ["success", "failure", "mixed", "observed"]},
            "expected_revision": {"type": "integer", "minimum": 1},
            "expected_hash": {"type": "string", "description": "本轮 manual_get 返回的 hash。manual_replace 和 manual_restore 必填"},
            "revision": {"type": "integer", "minimum": 1, "description": "仅 manual_restore：要恢复的历史修订号"},
            "reason": {"type": "string", "description": "manual_replace 和 manual_restore 必填，说明本次修改原因"},
        },
        "required": ["operation"],
    }
    # 卡片改动随本轮提交一起落库；手册改动按 hash 前置条件，即时生效。

    def __init__(self, cards: SqliteMemoryStore, manual: MarkdownDocuments, *, validation_config=None) -> None:
        from agent.types.memory.validation import MemoryValidationConfig
        self.validation_config = validation_config or MemoryValidationConfig()
        self.parameters = copy.deepcopy(self.parameters)
        self.parameters["properties"]["keywords"]["maxItems"] = self.validation_config.max_keywords
        self._cards = cards
        self._manual = manual

    def execute(self, arguments: dict, *, context: ToolInvocationContext) -> ToolCallResult:
        scope = context.memory_scope
        source_message_id = context.source_message_id
        if not is_personal_scope(scope):
            return ToolCallResult(ok=False, error="缺少当前用户的 memory scope")
        operation = arguments.get("operation")
        if isinstance(operation, str) and operation.startswith("manual_"):
            unsupported = set(arguments) - set(self.parameters["properties"])
            if unsupported:
                return ToolCallResult(ok=False, error="个人手册不接受路径、目标身份或其他未声明参数")
        if operation in {"card_update", "card_delete"}:
            if not isinstance(source_message_id, str) or not source_message_id:
                return ToolCallResult(ok=False, error="缺少当前用户消息引用")
            try:
                payload = self._stage_card(operation, arguments, scope)
            except (ValueError, TypeError) as exc:
                return ToolCallResult(ok=False, error=str(exc))
            return ToolCallResult(
                ok=True,
                output=tool_output("卡片修改已接收，将在本轮对话提交时确认。"),
                pending_mutation=MemoryMutationItem.model_validate(payload),
            )
        try:
            if operation == "manual_get":
                current = self._manual.read(scope)
                result = {
                    "content": current.snapshot.content,
                    "hash": current.disk_hash,
                    "revision": current.revision,
                    "recommended_headings": list(self._manual.config.recommended_headings),
                    "diagnostics": [diagnostic.model_dump() for diagnostic in current.diagnostics],
                }
            elif operation == "manual_replace":
                content = arguments.get("content")
                expected_hash = arguments.get("expected_hash")
                reason = arguments.get("reason")
                if (not isinstance(content, str)
                    or not isinstance(expected_hash, str) or not expected_hash
                    or not isinstance(reason, str) or not reason):
                    raise ValueError("manual_replace 需要 content、expected_hash 和 reason")
                from agent.core.memory.memory_trace import trace_operation
                before = self._manual.read(scope)
                with trace_operation("markdown.replace", inputs=dict(source_ref="file:"+before.snapshot.path,
                        source_version=before.snapshot.content_hash, content=before.snapshot.content)) as evidence:
                    snapshot = self._manual.replace_user(
                        scope, content, expected_hash=expected_hash, actor="model", reason=reason,
                        source_ref=f"message:{source_message_id}" if source_message_id else None)
                    evidence["outputs"] = dict(source_ref="file:"+snapshot.path, source_version=snapshot.content_hash, content=snapshot.content)
                result = {"hash": snapshot.content_hash}
            elif operation == "manual_restore":
                expected_hash = arguments.get("expected_hash")
                reason = arguments.get("reason")
                revision = arguments.get("revision")
                if not isinstance(expected_hash, str) or not expected_hash:
                    raise ValueError("manual_restore 需要 expected_hash")
                if not isinstance(reason, str) or not reason:
                    raise ValueError("manual_restore 需要 reason")
                from agent.core.memory.memory_trace import trace_operation
                before = self._manual.read(scope)
                with trace_operation("markdown.restore", inputs=dict(source_ref="file:"+before.snapshot.path,
                        source_version=before.snapshot.content_hash, content=before.snapshot.content, target_revision=revision)) as evidence:
                    snapshot = self._manual.restore_user(
                        scope, int(revision), expected_hash=expected_hash, actor="model", reason=reason,
                        source_ref=f"message:{source_message_id}" if source_message_id else None)
                    evidence["outputs"] = dict(source_ref="file:"+snapshot.path, source_version=snapshot.content_hash, content=snapshot.content)
                result = {"hash": snapshot.content_hash}
            else:
                return ToolCallResult(ok=False, error="未知 memory_edit operation")
        except (MemoryManualError, MarkdownRevisionConflictError, ValueError, TypeError) as exc:
            return ToolCallResult(ok=False, error=str(exc))
        from agent.core.prompt.renderers import render_tool_result
        return ToolCallResult(ok=True, output=tool_output(
            "手册操作已提交。\n" + render_tool_result(self.name, result), **result,
        ))

    def _stage_card(self,operation,arguments,scope):
        unsupported=set(arguments)-set(self.parameters['properties'])
        if unsupported: raise ValueError('卡片修改包含未声明字段：'+','.join(sorted(unsupported)))
        card_id=str(arguments.get('card_id') or '').strip().removeprefix('card:')
        existing=self._cards.get(card_id,scope_key=scope.storage_key)
        if existing is None: raise ValueError('卡片不存在或不属于当前用户')
        if existing.status.value not in ('active','disabled'): raise ValueError('卡片已被替代或删除')
        revision=self._revision(arguments)
        if revision!=existing.revision: raise ValueError('卡片正文版本已变化')
        if operation=='card_delete':
            return dict(operation='delete',card_id=card_id,expected_revision=revision)
        payload=dict(existing.payload)
        fields=('applicability','action','outcome','limitations','outcome_status') if existing.kind.value=='reusable_experience' else ('content',)
        if existing.kind.value=='reusable_experience' and arguments.get('content') is not None:
            raise ValueError('经验修改结构化字段，正文由程序生成')
        if existing.kind.value!='reusable_experience' and any(arguments.get(key) is not None for key in _EXPERIENCE_FIELDS):
            raise ValueError('事实不填写经验字段')
        for key in fields:
            if key in arguments:
                if not isinstance(arguments[key],str) or not arguments[key].strip(): raise ValueError('正文业务字段不能为空')
                payload[key]=arguments[key].strip()
        if not any(key in arguments for key in (*fields,'keywords')): raise ValueError('没有提供要修改的业务字段')
        return dict(operation='update',card_id=card_id,expected_revision=revision,payload=payload,
                    keywords=arguments.get('keywords',existing.keywords))

    @staticmethod
    def _revision(arguments: dict) -> int:
        value = arguments.get("expected_revision")
        if value is None:
            raise ValueError("卡片修改需要 expected_revision，取 memory_search 结果中的 revision")
        revision = int(value)
        if revision < 1:
            raise ValueError("expected_revision 必须大于 0")
        return revision
