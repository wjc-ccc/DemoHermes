"""固定 Perception 主链：加载 → 分级 → 构建。"""
from __future__ import annotations

import copy
import logging
import time
from dataclasses import dataclass
from functools import wraps
from typing import TYPE_CHECKING, Callable, Mapping, Sequence

from agent.types.prompt import PromptConfig
from agent.types.context import (
    Anchor,
)
from agent.types.conversation import Message, Session
from .perception_admission import AdmissionPlan, admit, mark_readback_miss
from . import perception_anchor as _anchor
from agent.types.perception.admission import AdmissionAction, AdmissionPolicy
from agent.types.perception.result import AnchorStatus, Decision, PerceptionMetrics, PerceptionRecord, PerceptionResult
from agent.types.perception.engine import PerceptionConfig
from agent.core.perception.context_item import ContextItem, HistoryTurn, _LoadedContext
from agent.types.perception.priority import Priority
from agent.types.perception.snapshot import ContextBlock, ContextSnapshot

if TYPE_CHECKING:
    from agent.types.perception.judge import ContextJudge
    from .perception_trace import PerceptionTrace

logger = logging.getLogger(__name__)

## 固定对应的权限级别


def _capture_auxiliary(method):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        begin = getattr(self._anchor_builder, "begin_capture", None)
        take = getattr(self._anchor_builder, "take_calls", None)
        if begin:
            begin()
        started = time.perf_counter()
        try:
            return method(self, *args, **kwargs)
        except Exception:
            if self._trace is not None:
                self._trace.record_failure(kwargs.get("trace_id", "context"), kwargs.get("iteration") or 1,
                    "context_build_failed", duration_ms=max(0, int((time.perf_counter() - started) * 1000)))
            raise
        finally:
            calls = take() if take else ()
            if calls and self._trace is not None:
                self._trace.record_auxiliary(kwargs.get("trace_id", "context"), kwargs.get("iteration"), calls)
    return wrapped



## grade阶段产物 此时只差组装上下文 anchor已经生成完毕
@dataclass
class _GradeResult:
    """grade 阶段的内部计划，不暴露给 Perception 调用方。"""

    selected: list[ContextItem] # 选择的上下文
    lazyload: list[ContextItem] # P3级别上下文list
    records: tuple[PerceptionRecord, ...] 
    anchor: Anchor | None # anchor 作为
    anchor_status: AnchorStatus
    anchor_builder_attempts: int
    anchor_error_code: str | None
    admission: AdmissionPlan

class PerceptionBuilder:
    """上下文唯一入口；固定执行 load、grade、build 三个阶段。"""
    ## perception才进行对应的
    def __init__(
        self,
        *,
        trace: PerceptionTrace | None = None,
        anchor_builder: Callable[
            [Mapping[str, object]], Mapping[str, object]
        ] | None = None,
        context_judge: ContextJudge | None = None,
        admission_policy: AdmissionPolicy | None = None,
        config: PerceptionConfig | None = None,
        prompt_config: PromptConfig | None = None,
        events=None,
    ) -> None:
        """注入旁路 Trace、Anchor 模型 Adapter 与准入判官。"""
        self._trace = trace
        self._events = events
        self._anchor_builder = anchor_builder
        self._context_judge = context_judge
        self._admission_policy = admission_policy or AdmissionPolicy()
        self.config = config or PerceptionConfig()
        self.prompts = prompt_config or PromptConfig() ##中间介绍prompt config
        self._projected_ids: dict[str, set[str]] = {}

    @_capture_auxiliary
    def build(
        self,
        session: Session,
        *,
        snapshots: Sequence[ContextSnapshot | None] = (),
        ephemeral_prompt: str | None = None,
        trace_id: str = "context",
        iteration: int | None = None,
    ) -> PerceptionResult:
        """构建模型模块的统一输入；各 provider 在 model 模块转换传输协议。"""
        build_started = time.perf_counter()
        pinned = self._apply_readbacks(session, trace_id)

        ## 把每一个模块的render函数调用 作为我们的一个block 然后分出优先级
        blocks = tuple(block for snapshot in snapshots if snapshot is not None for block in snapshot.render())
        tool_schemas = tuple(schema for block in blocks if block.kind == "tool_schemas" for schema in block.schemas)
        ## 加载所有的context item
        loaded = self._load(session, blocks=blocks, ephemeral_prompt=ephemeral_prompt)
        ## 按照规则分好级别
        graded = self._grade(loaded, input_token_count=_last_input_usage(session))
        ## 最终传入的信息（包含selected的部分 和 懒加载的部分）
        messages = self._build_messages(graded.selected, graded.lazyload)
        anchor_updated = graded.anchor_status in {"created", "extended"}
        admission = graded.admission
        metrics = self._measure(loaded, graded, messages, trace_id)
        metrics.build_duration_ms = max(0, int((time.perf_counter() - build_started) * 1000))
        metrics.trigger_input_tokens = _last_input_usage(session)
        metrics.compression_trigger_tokens = self.config.anchor_config.compression_trigger_tokens
        if anchor_updated and graded.anchor is not None:
            session.context_anchor = graded.anchor
        if admission.updated:
            session.context_verdicts = dict(admission.verdicts)

        ## 记录落库的最终结果
        result = PerceptionResult(
            messages=messages,
            tool_schemas=tool_schemas,
            metrics=metrics,
            included_message_ids=tuple(item.message_id for item in graded.selected if item.message_id),
            included_experience_ids=tuple(item.message_id for item in graded.selected
                                          if item.kind == "memory_experience" and item.message_id),
            applied_admission_message_ids=tuple(
                item.message_id for item in graded.selected
                if item.raw_message is not None and item.message_id
                and item.name in admission.projected
            ),
            output_token_limit=self.config.output_token_limit,
        )
        if self._trace is not None:
            self._trace.record(result, iteration=iteration, records=graded.records)
        previous = self._projected_ids.get(trace_id, set())
        newly = set(result.applied_admission_message_ids) - previous
        if newly:
            self._projected_ids[trace_id] = previous | newly
        if self._trace is not None and iteration is not None:
            if newly:
                self._trace.record_projection(trace_id, iteration, len(newly))
            for _item in pinned:
                self._trace.record_readback_miss(trace_id, iteration)
        if self._events is not None and pinned:
            from agent.types.events import LoopEvent
            for item in pinned:
                self._events.publish(LoopEvent(type="context_admission_miss", turn_id=trace_id,
                    session_id=session.session_id, session_key=session.session_key,
                    data=dict(message_id=item.message_id, tool_call_id=item.tool_call_id,
                              source=item.source, score=item.score, reason=item.reason)))
        return result

    def _apply_readbacks(self, session, trace_id):
        """本轮已成功的 memory_read 若读回被投影移出的结果，在本次构建前钉住全文。"""
        projected = self._projected_ids.get(trace_id, ())
        pinned = []
        for call in session.tool_calls:
            if (call.turn_id != trace_id or not call.ok or call.tool_name != "memory_read"
                    or not call.readback_reference):
                continue
            verdicts, item = mark_readback_miss(
                session.context_verdicts, call.readback_reference, applied_message_ids=projected,
            )
            if item is None:
                continue
            session.context_verdicts = verdicts
            pinned.append(item)
        return pinned

    def _measure(self, loaded, graded, messages, trace_id) -> PerceptionMetrics:
        """唯一指标计算位置，只读取阶段结果。"""
        selected_names = {item.name for item in graded.selected}
        admission = graded.admission
        return PerceptionMetrics(
            trace_id=trace_id or "context",
            protected_error_missing_count=sum(
                item.is_error
                and item.priority in {Priority.P0, Priority.P1}
                and item.name not in selected_names
                for item in loaded.items
            ),
            anchor_status=graded.anchor_status,
            anchor_covered_turns=(
                graded.anchor.covered_turn_count if graded.anchor is not None else 0
            ),
            anchor_builder_attempts=graded.anchor_builder_attempts,
            anchor_error_code=graded.anchor_error_code,
            admission_mode=self._admission_policy.mode,
            admission_candidates=admission.candidates,
            admission_judged_count=admission.judged,
            admission_judge_failures=admission.judge_failures,
            admission_judge_latency_ms=admission.judge_latency_ms,
            admission_rule_count=admission.rule_count,
            admission_trimmed_count=admission.trimmed,
            admission_deferred_count=admission.deferred,
        )


    ## 加载无需历史数据（记忆 skill 经验） + 加载历史数据（session） + 加载anchor（校验后放入p2a） + 
    def _load(
        self,
        session: Session,
        *,
        blocks: Sequence[ContextBlock],
        ephemeral_prompt: str | None,
    ) -> _LoadedContext:
        """加载固定来源，校验 Anchor，并统一转换成 ContextItem。"""
        tagged = self._load_nonhistory(blocks=blocks, ephemeral_prompt=ephemeral_prompt)
        nonhistory = _items_from_nonhistory(tagged, config=self.config)
        history = self._history_items(session, len(nonhistory) + 1)
        calls = {call.tool_call_id: call for call in session.tool_calls}
        history = tuple(item.model_copy(update={
                            "tool_status": calls[item.tool_fact_id].status,
                            "tool_effect_state": calls[item.tool_fact_id].effect_state
                            or (calls[item.tool_fact_id].action_evidence.effect_state
                                if calls[item.tool_fact_id].action_evidence else None),
                        })
                        if item.tool_fact_id in calls else item for item in history)
        history_turns = _history_turns(history)

        stored_anchor, anchor_error_code = _anchor.coerce_anchor(
            session.context_anchor if self.config.anchor_config.enabled else None
        )
        if stored_anchor is not None:
            anchor_error_code = _anchor.validate_stored_anchor(
                stored_anchor,
                session_id=session.session_id,
                turns=history_turns,
            )
            if anchor_error_code is not None:
                stored_anchor = None

        anchor_items: tuple[ContextItem, ...] = ()
        if stored_anchor is not None:
            anchor_items = (
                _anchor.context_item_from_anchor(
                    stored_anchor,
                    seq=_anchor.anchor_sequence(history_turns),
                ),
            )

        return _LoadedContext(
            session_id=session.session_id,
            items=(*nonhistory, *anchor_items, *history),
            history_turns=history_turns,
            anchor=stored_anchor,
            anchor_error_code=anchor_error_code,
            verdicts=dict(getattr(session, "context_verdicts", None) or {}),
        )
    ## 固定手册、skill 和临时提示；轮次经验已经随 Session 历史加载。
    def _load_nonhistory(
        self,
        *,
        blocks: Sequence[ContextBlock],
        ephemeral_prompt: str | None,
    ) -> list[tuple[str, dict]]:
        """按固定顺序加载系统、快照渲染块和临时提示。"""
        tagged: list[tuple[str, dict]] = []
        tagged.append(("system_prompt", {"role": "system", "content": self.prompts.system_prompt}))
        for kind in self.config.snapshot_order:
            tagged.extend(
                (block.kind, {"role": "system", "content": block.content})
                for block in blocks if block.kind == kind and block.content
            )
        if ephemeral_prompt:
            tagged.append(("ephemeral", {"role": "system", "content": ephemeral_prompt}))
        return tagged

    ## 每个历史会话messag转为原子记忆  最近的对话 p0  最近的agent执行or回复 p1 session存储的对话 p2
    def _history_items(
        self, session: Session, history_start_seq: int
    ) -> tuple[ContextItem, ...]:
        """保留 message_id/seq_id，把 Session 历史映射成可分级原子。"""
        messages = session.messages
        last_user_position = next(
            (
                position
                for position in range(len(messages) - 1, -1, -1)
                if messages[position].role == "user" and messages[position].source_type != "system_injected"
            ),
            None,
        )
        failed_protocol_ids = set()
        for position, request in enumerate(messages):
            issued = session.issued_calls(request) if request.role == "assistant" else []
            if request.status != "failed" or not issued:
                continue
            ids = {call.tool_call_id for call in issued}
            observations = []
            for following in messages[position + 1:]:
                if following.role != "tool":
                    break
                if following.tool_call_id in ids:
                    observations.append(following)
            if any(_is_tool_error(self._map_message(item, session), config=self.config) for item in observations):
                failed_protocol_ids.update((request.message_id, *(item.message_id for item in observations)))
        items: list[ContextItem] = []
        for position, source in enumerate(messages):
            if source.status == "failed" and source.role != "user" and source.message_id not in failed_protocol_ids:
                continue
            if last_user_position is not None and position == last_user_position:
                priority = Priority.P0
            elif last_user_position is not None and position > last_user_position:
                priority = Priority.P1
            else:
                priority = Priority.P2
            mapped = self._map_message(source, session)
            items.append(ContextItem(
                name=f"history:seq:{source.seq_id}",
                kind=("memory_experience" if source.role == "user" and source.source_type == "system_injected"
                      else "history"),
                priority=priority,
                message=mapped,
                is_error=_is_tool_error(mapped, config=self.config),
                seq=history_start_seq + position,
                message_id=source.message_id,
                session_seq=source.seq_id,
                tool_fact_id=source.tool_call_id if source.role == "tool" else None,
                tool_status=("error" if _is_tool_error(mapped, config=self.config) else "success") if source.role == "tool" else None,
            ))
        return tuple(items)

    def _grade(self, loaded, *, input_token_count: int | None) -> _GradeResult:
        """Select history using provider usage; never measure local token cost."""
        anchor_config = self.config.anchor_config
        threshold = anchor_config.compression_trigger_tokens
        usage = input_token_count / threshold if input_token_count is not None and threshold else 0.0
        mustload = [item for item in loaded.items if item.priority in {Priority.P0, Priority.P1}]
        reasons = {
            item.name: ("selected", "protected_error" if item.is_error else
                        "keep_p0" if item.priority == Priority.P0 else "keep_p1")
            for item in mustload
        }
        turns = tuple(turn for turn in loaded.history_turns
                      if turn and all(item.priority == Priority.P2 for item in turn))
        covered = loaded.anchor.covered_turn_count if loaded.anchor else 0
        admission = admit(
            turns, covered_count=covered,
            live_items=[item for item in mustload if item.session_seq is not None],
            usage=usage, policy=self._admission_policy, judge=self._context_judge,
            stored=loaded.verdicts,
        )
        turns = tuple(tuple(admission.projected.get(item.name, item) for item in turn) for turn in turns)
        records = [admission.projected.get(item.name, item) for item in loaded.items]
        selected = list(mustload)
        for item in loaded.items:
            if item.priority == Priority.P2 and item.session_seq is None and item.kind != "p2_anchor":
                selected.append(item)
                reasons[item.name] = ("selected", "keep_p2_context")
        anchor = loaded.anchor
        status = "reused" if anchor else "not_needed"
        attempts, error_code = 0, loaded.anchor_error_code
        # 先应用 Admission 投影，再按 Anchor 自己的阈值选择待压缩前缀。
        uncovered = turns[covered:]
        keep_recent = anchor_config.keep_recent_turns
        candidates = ()
        if (anchor_config.enabled and threshold is not None
                and input_token_count is not None and input_token_count >= threshold
                and len(uncovered) > keep_recent):
            candidates = uncovered[:len(uncovered) - keep_recent]

        if candidates:
            if self._anchor_builder is None:
                error_code = "anchor_builder_unavailable"
                status = "raw_fallback"
            else:
                coverage = _anchor.coverage_turns(turns, covered, candidates)
                built, item, attempts, build_error = _anchor.try_build_anchor(
                    loaded, builder=self._anchor_builder, coverage_turns=coverage,
                    candidate_turns=candidates, config=anchor_config,
                )
                if built is None or item is None:
                    error_code = build_error or "anchor_output_invalid"
                    status = "raw_fallback"
                else:
                    anchor = built
                    status = "extended" if loaded.anchor else "created"
                    covered = len(coverage)
                    records = [record for record in records if record.name != "p2_anchor"]
                    records.append(item)
        if status == "raw_fallback":
            # No local budget decides whether the original evidence may be sent.
            records = [record for record in records if record.name != "p2_anchor"]
            for turn in turns:
                selected.extend(turn)
                for item in turn:
                    reasons[item.name] = ("selected", "anchor_failed_raw_fallback")
        else:
            if anchor is not None:
                item = _anchor.context_item_from_anchor(anchor, seq=_anchor.anchor_sequence(loaded.history_turns))
                selected.append(item)
                reasons[item.name] = ("selected", "p2_anchor_" + status)
            for index, turn in enumerate(turns):
                for item in turn:
                    if index < covered:
                        reasons[item.name] = ("compressed", "covered_by_anchor")
                    else:
                        selected.append(item)
                        reasons[item.name] = ("selected", "p2_recent_raw" if candidates else "p2_raw")
        lazyload = [item for item in loaded.items if item.priority == Priority.P3]
        for item in lazyload:
            reasons[item.name] = ("lazyload", "p3_lazyload")
        selected.sort(key=lambda item: item.seq)
        return _GradeResult(
            selected=selected, lazyload=lazyload,
            records=_make_records(records, reasons, admission.notes), anchor=anchor,
            anchor_status=status, anchor_builder_attempts=attempts,
            anchor_error_code=error_code, admission=admission,
        )

    @staticmethod
    def _build_messages(
        selected: Sequence[ContextItem], lazyload: Sequence[ContextItem]
    ) -> list[dict]:
        """按统一 seq 构建正文，P3 永远只追加 handle。"""
        messages = [copy.deepcopy(item.message) for item in sorted(selected, key=lambda item: item.seq)]
        lazy = _lazy_context_block(lazyload)
        if lazy:
            messages.append({"role": "system", "content": lazy})
        return messages

    @staticmethod
    def _map_message(message: Message, session: Session | None = None) -> dict:
        """映射到 model 模块统一输入，具体 provider 协议由对应模型实现转换。"""
        if message.role == "assistant" and session is not None:
            calls = session.issued_calls(message)
            if calls:
                return {
                    "role": "assistant",
                    "content": message.content_text or None,
                    "tool_calls": [
                        {
                            "id": call.protocol_id,
                            "type": "function",
                            "function": {"name": call.tool_name, "arguments": call.protocol_arguments()},
                        }
                        for call in calls
                    ],
                }
        if message.role == "tool":
            protocol = ""
            if message.tool_call_id and session is not None:
                matched = next((call for call in session.tool_calls if call.tool_call_id == message.tool_call_id), None)
                protocol = matched.protocol_id if matched is not None else message.tool_call_id
            return {"role": "tool", "tool_call_id": protocol, "content": message.content_text}
        mapped = {"role": message.role, "content": message.content_text}
        if message.role == "user":
            images = [
                {"path": part.path, "mime_type": part.mime_type, "file_name": part.file_name}
                for part in message.attachments if part.type == "image" and part.path
            ]
            if images:
                mapped["_images"] = images
        return mapped


def _items_from_nonhistory(
    tagged: Sequence[tuple[str, dict]], *, config=None,
) -> tuple[ContextItem, ...]:
    """把非历史来源转换成固定优先级原子。"""
    config = config or PerceptionConfig()
    items: list[ContextItem] = []
    for seq, (kind, message) in enumerate(tagged):
        priority = (
            Priority.P0
            if kind in config.p0_kinds
            else Priority.P1
            if kind in config.p1_kinds
            else Priority.P2
        )
        items.append(ContextItem(
            name=kind,
            kind=kind,
            priority=priority,
            message=message,
            seq=seq,
        ))
    return tuple(items)


def _history_turns(items: Sequence[ContextItem]) -> tuple[HistoryTurn, ...]:
    """以真实 user 为起点；附属经验和 assistant/tool 随同一轮保留或压缩。"""
    turns: list[HistoryTurn] = []
    current: list[ContextItem] = []
    for item in sorted(items, key=lambda candidate: candidate.seq):
        if item.message.get("role") == "user" and item.kind != "memory_experience" and current:
            turns.append(tuple(current))
            current = [item]
        else:
            current.append(item)
    if current:
        turns.append(tuple(current))
    return tuple(turns)


def _is_tool_error(message: dict, *, config=None) -> bool:
    return bool(message.get("role") == "tool"
                and str(message.get("content") or "").startswith((config or PerceptionConfig()).tool_fail_prefix))


def _make_records(
    items: Sequence[ContextItem],
    reasons: dict[str, tuple[Decision, str]],
    admission_notes: Mapping[str, tuple[AdmissionAction, str]],
) -> tuple[PerceptionRecord, ...]:
    """保留构建期的来源选择结果，不复制正文。"""
    unique = {item.name: item for item in items}
    return tuple(
        PerceptionRecord(
            admission_action=admission_notes.get(item.name, (None, ""))[0],
            admission_reason=admission_notes.get(item.name, (None, ""))[1],
            item_name=item.name,
            priority=item.priority,
            decision=reasons.get(item.name, ("dropped", "unclassified"))[0],
            reason=reasons.get(item.name, ("dropped", "unclassified"))[1],
            kind=item.kind,
        )
        for item in sorted(unique.values(), key=lambda candidate: candidate.seq)
    )


def _lazy_context_block(items: Sequence[ContextItem]) -> str:
    """把 P3 项构建成只含 handle、不含正文的 lazy-context 消息。"""
    if not items:
        return ""
    handles = "\n".join(f"- {item.origin_ref or item.name}" for item in items)
    return (
        "<lazy-context>\n"
        f"{handles}\n"
        "用 memory_read 按 handle 读取全文，正文不在上下文中。\n"
        "</lazy-context>"
    )


def _last_input_usage(session: Session) -> int | None:
    """Read explicit session state; missing usage stays unknown."""
    return session.last_input_tokens
