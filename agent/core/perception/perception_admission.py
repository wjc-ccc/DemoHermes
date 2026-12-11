"""条目级上下文准入：历史工具结果按相关度和判官概率分为 keep / trim / defer。

只处理 P2 中尚未被 Anchor 覆盖的、足够长的、非报错的工具结果；用户消息、
assistant 消息、P0/P1 一律不碰。trim/defer 只改发给模型的投影，原文仍在
Session 与 tool_calls 表中，可用 memory_read(tool:<id>) 读回；读回即视为判错，
该条被钉住为全文。定案按 message_id 粘住，只升级不降级，避免反复改写前缀。
"""
from __future__ import annotations

import json
import math
import re
import time
from dataclasses import dataclass, field
from typing import Mapping, Sequence

from agent.types.context import AdmissionVerdict
from agent.types.perception.judge import ContextJudge, ContextJudgeRequest
from agent.core.perception.errors import ContextJudgeError
from agent.types.perception.admission import AdmissionAction, AdmissionBand, AdmissionConfig, AdmissionPolicy
from agent.core.perception.context_item import ContextItem, HistoryTurn

_SEVERITY: dict[str, int] = {"keep": 0, "trim": 1, "defer": 2}
_TERM_SPLIT = re.compile(r"[^\w.\-]+", re.UNICODE)


@dataclass(frozen=True)
class _Call:
    """历史中的一次工具调用请求。"""

    seq: int
    tool_call_id: str
    name: str
    arguments: dict
    signature: str


@dataclass(frozen=True)
class _Candidate:
    """一条可被准入判定的历史工具结果。"""

    item: ContextItem
    tool_call_id: str
    call: _Call | None
    content: str
    age_turns: int
    calls_since: int
    relevance: float


@dataclass
class AdmissionPlan:
    """一次构建的准入结果；projected 仅在 active 下非空。"""

    projected: dict[str, ContextItem] = field(default_factory=dict)
    notes: dict[str, tuple[AdmissionAction, str]] = field(default_factory=dict)
    verdicts: dict[str, AdmissionVerdict] = field(default_factory=dict)
    updated: bool = False
    candidates: int = 0
    judged: int = 0
    judge_failures: int = 0
    judge_latency_ms: int = 0
    rule_count: int = 0
    trimmed: int = 0
    deferred: int = 0


def admit(
    p2_turns: Sequence[HistoryTurn],
    *,
    covered_count: int,
    live_items: Sequence[ContextItem],
    usage: float,
    policy: AdmissionConfig,
    judge: ContextJudge | None,
    stored: Mapping[str, AdmissionVerdict],
) -> AdmissionPlan:
    """对未被 Anchor 覆盖的 P2 工具结果给出定案，并在 active 下产出投影。"""
    plan = AdmissionPlan(verdicts=dict(stored))
    if policy.mode == "off":
        return plan

    history = sorted(
        [item for turn in p2_turns for item in turn] + list(live_items),
        key=lambda item: item.seq,
    )
    calls = _calls_of(history)
    user_seqs = [item.seq for item in history
                 if item.message.get("role") == "user" and item.kind != "memory_experience"]
    live_texts = [(item.seq, _searchable_text(item, policy=policy)) for item in history]
    goal = _goal_of(history)
    band = _band_for(usage, policy.bands)

    candidates = [
        candidate
        for turn in p2_turns[covered_count:]
        for item in turn
        if (candidate := _candidate_of(
            item, policy, calls, user_seqs, live_texts
        )) is not None
    ]
    plan.candidates = len(candidates)
    if judge is None:
        # 本次完全跳过准入和已有定案投影；原文继续进入上下文。
        return plan

    # 旧版规则和先验定案都重新送判；读回钉住的保留。
    stored = {key: verdict for key, verdict in stored.items()
              if verdict.source == "judge" or verdict.missed}
    discarded_unjudged = len(stored) != len(plan.verdicts)
    plan.verdicts = dict(stored)
    plan.updated = discarded_unjudged

    decided: dict[str, AdmissionVerdict] = {}
    pending: list[_Candidate] = []
    for candidate in candidates:
        message_id = candidate.item.message_id or ""
        previous = stored.get(message_id)
        if previous is not None:
            current = _escalate(previous, band)
            decided[message_id] = current
            if current != previous:
                plan.updated = True
            continue
        if band is None:
            continue
        pending.append(candidate)

    if pending and band is not None:
        for verdict in _judge_pending(pending, goal, policy, judge, band, plan):
            decided[verdict.message_id] = verdict
            plan.updated = True
        if plan.judge_failures:
            # 本次判官不可用：缓存也不产生投影，避免故障时继续压缩。
            plan.updated = discarded_unjudged
            return plan

    for candidate in candidates:
        message_id = candidate.item.message_id or ""
        verdict = decided.get(message_id)
        if verdict is None:
            continue
        plan.verdicts[message_id] = verdict
        action = verdict.action
        if verdict.missed:
            plan.notes[candidate.item.name] = ("keep", f"读回误判后钉住：{verdict.reason}")
            continue
        projected = _project(candidate, verdict, policy)
        if projected is None:
            plan.notes[candidate.item.name] = ("keep", verdict.reason)
            continue
        plan.notes[candidate.item.name] = (action, verdict.reason)

        if action == "trim":
            plan.trimmed += 1
        else:
            plan.deferred += 1
        if policy.mode == "active":
            plan.projected[candidate.item.name] = projected
    return plan


def mark_readback_miss(
    verdicts: Mapping[str, AdmissionVerdict], reference: str,
    *, applied_message_ids: Sequence[str] = (),
) -> tuple[dict[str, AdmissionVerdict], AdmissionVerdict | None]:
    """模型读回了被移出/裁剪的结果：该定案判错，钉住为全文。"""
    prefix, _, tool_call_id = reference.partition(":")
    if prefix not in {"tool", "message"} or not tool_call_id:
        return dict(verdicts), None
    for key, verdict in verdicts.items():
        if key not in applied_message_ids:
            continue
        identity = verdict.tool_call_id if prefix == "tool" else verdict.message_id
        if identity != tool_call_id or verdict.missed:
            continue
        if verdict.action == "keep":
            return dict(verdicts), None
        pinned = verdict.model_copy(update={"action": "keep", "missed": True})
        return {**verdicts, key: pinned}, pinned
    return dict(verdicts), None


def _judge_pending(
    pending: Sequence[_Candidate],
    goal: str,
    policy: AdmissionConfig,
    judge: ContextJudge,
    band: AdmissionBand,
    plan: AdmissionPlan,
) -> list[AdmissionVerdict]:
    """送判完整结果；失败或未回答的条目保留原文，不落先验定案。"""
    ordered = sorted(pending, key=lambda candidate: -len(candidate.content))
    selected = ordered[: policy.max_judged]
    if not selected:
        return []
    requests = [
        ContextJudgeRequest(
            item_id=candidate.item.message_id or candidate.item.name,
            goal=goal,
            call=(f"{candidate.call.name} {candidate.call.signature}"
                  if candidate.call is not None else "tool"),
            result_text=candidate.content,
            result_chars=len(candidate.content),
            age_turns=candidate.age_turns,
            calls_since=candidate.calls_since,
        )
        for candidate in selected
    ]
    started = time.perf_counter()
    try:
        results = judge.judge(requests)
    except ContextJudgeError:
        plan.judge_failures += 1
        plan.judge_latency_ms = int((time.perf_counter() - started) * 1000)
        return []
    except Exception:  # 判官故障绝不阻断主链
        plan.judge_failures += 1
        plan.judge_latency_ms = int((time.perf_counter() - started) * 1000)
        return []
    plan.judge_latency_ms = int((time.perf_counter() - started) * 1000)
    plan.judged = len(selected)

    by_id = {result.item_id: result for result in results}
    verdicts: list[AdmissionVerdict] = []
    for candidate, request in zip(selected, requests):
        result = by_id.get(request.item_id)
        if (result is None or result.still_needed is None
                or not math.isfinite(result.still_needed) or not 0 <= result.still_needed <= 1):
            continue
        score = (
            policy.judge_weight * result.still_needed
            + (1 - policy.judge_weight) * candidate.relevance
        )
        verdicts.append(_verdict(
            candidate,
            score=score,
            source="judge",
            reason=(
                f"判官 need={result.still_needed:.2f} "
                f"相关度={candidate.relevance:.2f}"
            ),
            band=band,
            kind=result.kind,
            still_needed=result.still_needed,
        ))
    return verdicts


def _verdict(
    candidate: _Candidate,
    *,
    score: float,
    source: str,
    reason: str,
    band: AdmissionBand,
    kind: str | None = None,
    still_needed: float | None = None,
) -> AdmissionVerdict:
    """把分数按当前档位落成定案。"""
    clamped = min(1.0, max(0.0, score))
    return AdmissionVerdict(
        message_id=candidate.item.message_id or "",
        tool_call_id=candidate.tool_call_id,
        action=_action_for(clamped, band),
        score=round(clamped, 4),
        source=source,  # type: ignore[arg-type]
        reason=reason,
        kind=kind,
        still_needed=still_needed,
    )


def _escalate(
    previous: AdmissionVerdict, band: AdmissionBand | None
) -> AdmissionVerdict:
    """已定案条目不重判；用量进入更高档时只按原分数升级，读回钉住的不动。"""
    if previous.missed or band is None:
        return previous
    action = _action_for(previous.score, band)
    if _SEVERITY[action] <= _SEVERITY[previous.action]:
        return previous
    return previous.model_copy(update={"action": action})


def _action_for(score: float, band: AdmissionBand) -> AdmissionAction:
    """三区间：低分移出，中间裁剪，高分保留全文。"""
    if score <= band.defer_below:
        return "defer"
    if score < band.trim_below:
        return "trim"
    return "keep"


def _band_for(
    usage: float, bands: Sequence[AdmissionBand]
) -> AdmissionBand | None:
    """返回当前用量已跨过的最高一档。"""
    current: AdmissionBand | None = None
    for band in bands:
        if usage >= band.usage:
            current = band
    return current


def _candidate_of(
    item: ContextItem,
    policy: AdmissionConfig,
    calls: Sequence[_Call],
    user_seqs: Sequence[int],
    live_texts: Sequence[tuple[int, str]],
) -> _Candidate | None:
    """只有足够老、足够长、非报错、可追溯的工具结果才有资格被判。"""
    if item.message.get("role") != "tool" or item.is_error or not item.message_id:
        return None
    content = item.message.get("content")
    if not isinstance(content, str) or len(content) < policy.min_chars:
        return None
    age = sum(seq > item.seq for seq in user_seqs)
    if age < policy.min_age_turns:
        return None
    provider_id = str(item.message.get("tool_call_id") or "")
    tool_call_id = item.tool_fact_id or provider_id
    call = next((call for call in reversed(calls)
                 if call.tool_call_id == provider_id and call.seq < item.seq), None)
    later_text = "\n".join(text for seq, text in live_texts if seq > item.seq)
    return _Candidate(
        item=item,
        tool_call_id=tool_call_id,
        call=call,
        content=content,
        age_turns=age,
        calls_since=sum(other.seq > item.seq for other in calls),
        relevance=_relevance(call, later_text, policy=policy),
    )


def _project(
    candidate: _Candidate,
    verdict: AdmissionVerdict,
    policy: AdmissionConfig,
) -> ContextItem | None:
    """渲染 trim/defer 后的工具消息；正文没有缩短时返回 None。"""
    if verdict.action == "keep":
        return None
    content = candidate.content
    hint = _recover_hint(candidate.tool_call_id, policy.readback)
    if verdict.action == "trim":
        edge = policy.edge_chars
        omitted = len(content) - 2 * edge
        if omitted < policy.trim_min_saving:
            return None
        text = (
            f"[上下文准入] {hint}\n{content[:edge]}\n"
            f"[上下文准入] 中间 {omitted} 字已省略（{verdict.reason}）。\n"
            f"{content[-edge:]}"
        )
    else:
        text = (
            f"[上下文准入] {_describe_call(candidate, policy=policy)} 的 {len(content)} 字输出已移出上下文"
            f"（{verdict.reason}）。{hint}"
        )
    message = {**candidate.item.message, "content": text}
    projected = candidate.item.model_copy(update={
        "message": message,
        "raw_message": candidate.item.message,
    })
    if len(text) >= len(content):
        return None
    return projected


def _recover_hint(tool_call_id: str, readback: bool) -> str:
    """告诉主模型如何取回全文。"""
    if readback and tool_call_id:
        return (f'原文保存在数据库，引用=tool:{tool_call_id}；缺少证据时直接调用 '
                f'memory_read(reference="tool:{tool_call_id}")，可用query定位目标片段。'
                '原样复制引用，不拼接目录，不通过read_file或bash读取数据库原文。')
    return "需要原文时重新执行该调用。"


def _calls_of(history: Sequence[ContextItem]) -> list[_Call]:
    """从 assistant 的 tool_calls 中按顺序提取全部调用。"""
    calls: list[_Call] = []
    for item in history:
        for raw in item.message.get("tool_calls") or ():
            if not isinstance(raw, Mapping):
                continue
            function = raw.get("function") or {}
            arguments_raw = str(function.get("arguments") or "{}")
            arguments = _parse_arguments(arguments_raw)
            calls.append(_Call(
                seq=item.seq,
                tool_call_id=str(raw.get("id") or ""),
                name=str(function.get("name") or raw.get("name") or "tool"),
                arguments=arguments,
                signature=json.dumps(arguments, ensure_ascii=False, sort_keys=True)
                if arguments
                else arguments_raw.strip(),
            ))
    return calls


def _parse_arguments(raw: str) -> dict:
    """解析工具参数 JSON；非法时视为空参数。"""
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _searchable_text(item: ContextItem, *, policy: AdmissionConfig | None = None) -> str:
    """消息正文与调用参数，用于后续对话的词面相关度。"""
    policy = policy or AdmissionConfig()
    parts = [str(item.message.get("content") or "")[:policy.live_text_chars]]
    for raw in item.message.get("tool_calls") or ():
        if isinstance(raw, Mapping):
            function = raw.get("function") or {}
            parts.append(str(function.get("arguments") or "")[:policy.live_text_chars])
    return "\n".join(parts).lower()


def _terms_of(call: _Call, *, policy: AdmissionConfig | None = None) -> list[str]:
    """文件名、标识符、检索词：后续对话回指这次调用时会用的词。"""
    policy = policy or AdmissionConfig()
    terms: dict[str, None] = {}
    for value in call.arguments.values():
        if not isinstance(value, str):
            continue
        for word in _TERM_SPLIT.split(value[:policy.term_source_chars]):
            term = word.strip(".-").lower()
            if len(term) >= policy.min_term_chars and term not in policy.common_terms and not term.isdigit():
                terms.setdefault(term)
    return list(terms)[:policy.max_terms]


def _relevance(call: _Call | None, later_text: str, *, policy: AdmissionConfig | None = None) -> float:
    """该调用的词项有多大比例仍出现在之后的对话里；无词项时取中性 0.5。"""
    policy = policy or AdmissionConfig()
    if call is None:
        return policy.neutral_relevance
    terms = _terms_of(call, policy=policy)
    if not terms:
        return policy.neutral_relevance
    return sum(term in later_text for term in terms) / len(terms)


def _goal_of(history: Sequence[ContextItem]) -> str:
    """完整用户消息拼成目标描述，不截断轮数和正文。"""
    users = [
        str(item.message.get("content") or "")
        for item in history
        if item.message.get("role") == "user" and item.kind != "memory_experience"
    ]
    return "\n\n".join(text for text in users if text)


def _describe_call(candidate: _Candidate, *, policy: AdmissionConfig | None = None) -> str:
    """单行调用描述，长参数截断。"""
    policy = policy or AdmissionConfig()
    call = candidate.call
    if call is None:
        return "tool"
    flat = " ".join(call.signature.split())
    if len(flat) > policy.call_chars:
        flat = flat[:policy.call_chars] + "…"
    return f"{call.name} {flat}".strip()
