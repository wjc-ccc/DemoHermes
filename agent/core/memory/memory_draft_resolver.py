"""将模型的轮次短编号解析为当前请求实际可见的来源；不查询或写入数据库。"""
from __future__ import annotations
import json
import re

from agent.types.memory.categories import UserCardKind
from agent.types.memory.extraction import (
    MemoryCardDraftItem,
    MemoryProposal,
    MemorySkipDraftItem,
    MemorySkip,
    MEMORY_EXTRACTOR_VERSION,
)
from agent.types.memory.items import make_slot_key
from .experience_rendering import experience_content
from .memory_claim_evidence import confirmed_event_schedule


def _project_keys(texts):
    names = set()
    for text in texts:
        names.update(re.findall(r"项目\s*[【「]([^】」]+)[】」]", text))
        for candidate in (text, *text.splitlines()):
            try:
                data = json.loads(candidate)
            except (ValueError, TypeError):
                continue
            if (
                isinstance(data, dict)
                and isinstance(data.get("project"), str)
                and data["project"].strip()
            ):
                names.add(data["project"])
    return {
        make_slot_key(UserCardKind.ONGOING_FACT, name, "entity").split(":", 2)[1]
        for name in names
    }


def _check_project_reference(target, texts, scope):
    if scope.project_id:
        return
    source_projects = _project_keys(texts.values())
    target_projects = _project_keys((target["payload"].get("content", ""),))
    if target["payload"].get("subject"):
        target_projects.add(
            make_slot_key(
                UserCardKind.ONGOING_FACT, target["payload"]["subject"], "entity"
            ).split(":", 2)[1]
        )
    if (
        source_projects
        and target_projects
        and source_projects.isdisjoint(target_projects)
    ):
        raise ValueError("明确项目来源与所引用卡片的项目不一致")


def resolve_sources(refs, group):
    available = {source["turn_ref"] for source in group}
    if not refs or not set(refs) <= available:
        raise ValueError("来源轮次不在本次模型请求中")
    messages, tools, spans, turn_ids = {}, {}, [], []
    for source in group:
        if source["turn_ref"] not in refs:
            continue
        if source["turn_id"] not in turn_ids:
            turn_ids.append(source["turn_id"])
        if source["user_text"]:
            identity = source["user_message_id"]
            messages.setdefault(identity, []).append(source["user_text"])
            spans.append(
                dict(
                    source_type="message",
                    source_id=identity,
                    offset=source.get("offset", 0),
                    length=len(source["user_text"]),
                )
            )
        for tool in source["tools"]:
            tools.setdefault(tool["tool_call_id"], []).append(tool["result"])
            spans.append(
                dict(
                    source_type="tool_call",
                    source_id=tool["tool_call_id"],
                    offset=tool.get("offset", 0),
                    length=len(tool["result"]),
                )
            )
            if tool.get("arguments"):
                arguments = json.dumps(
                    tool["arguments"], ensure_ascii=False, sort_keys=True
                )
                tools[tool["tool_call_id"]].append(arguments)
                spans.append(
                    dict(
                        source_type="tool_call",
                        source_id=tool["tool_call_id"],
                        source_field="arguments",
                        offset=0,
                        length=len(arguments),
                    )
                )
    if not messages and not tools:
        raise ValueError("所选轮次只有助手上下文，没有可引用来源")
    texts = {
        identity: "\n".join(dict.fromkeys(parts))
        for identity, parts in (*messages.items(), *tools.items())
    }
    return tuple(messages), tuple(tools), texts, spans, turn_ids


def resolve_draft(item, group, cards, scope, *, identity, evidence_config=None):
    draft = MemoryCardDraftItem.model_validate(item)
    if draft.kind is UserCardKind.STABLE_PREFERENCE and confirmed_event_schedule(
        draft.content or ""
    , config=evidence_config):
        raise ValueError("团队日程属于项目事实")
    messages, tools, texts, spans, _ = resolve_sources(draft.source_turn_refs, group)
    target = None
    support = ""
    subject, attribute = draft.subject, draft.attribute
    if draft.update_card_ref:
        target = next(
            (card for card in cards if card["card_ref"] == draft.update_card_ref), None
        )
        if not target or target["kind"] != draft.kind.value or not target["slot_key"]:
            raise ValueError("更正目标必须是已展示的同类别事实")
        _check_project_reference(target, texts, scope)
        subject, attribute = (
            target["payload"]["subject"],
            target["payload"]["attribute"],
        )
        support = target["payload"]["content"]
    if draft.kind is UserCardKind.REUSABLE_EXPERIENCE:
        if draft.content is not None or draft.attribute is not None:
            raise ValueError("经验只填写结构化经验字段")
        payload = {
            key: getattr(value, "value", value)
            for key in (
                "applicability",
                "action",
                "outcome",
                "limitations",
                "outcome_status",
            )
            if (value := getattr(draft, key)) is not None
        }
        if subject:
            payload["subject"] = subject
    else:
        if not subject or not attribute or not draft.content:
            raise ValueError("新事实必须给出对象、属性和正文")
        if any(
            getattr(draft, key) is not None
            for key in (
                "applicability",
                "action",
                "outcome",
                "limitations",
                "outcome_status",
            )
        ):
            raise ValueError("事实不填写经验字段")
        payload = dict(subject=subject, attribute=attribute, content=draft.content)
    from agent.types.memory.items import CardSourceRefItem

    refs = tuple(
        CardSourceRefItem(source_type=kind, source_id=value)
        for kind, ids in (("message", messages), ("tool_call", tools))
        for value in ids
    )
    return MemoryProposal(
        proposal_id=identity,
        kind=draft.kind,
        payload=payload,
        keywords=draft.keywords,
        source_refs=refs,
        source_turn_refs=draft.source_turn_refs,
        source_fragments=spans,
        source_texts=texts,
        update_target={"card_id": target["card_id"], "revision": target["revision"]}
        if target
        else None,
        support_text=support,
    )


def resolve_skip(item, group):
    from agent.types.memory.items import CardSourceRefItem

    draft = MemorySkipDraftItem.model_validate(item)
    messages, tools, _, _, _ = resolve_sources(draft.source_turn_refs, group)
    return MemorySkip(
        source_refs=tuple(
            CardSourceRefItem(source_type=kind, source_id=value)
            for kind, ids in (("message", messages), ("tool_call", tools))
            for value in ids
        ),
        source_turn_refs=draft.source_turn_refs,
        reason=draft.reason,
    )
