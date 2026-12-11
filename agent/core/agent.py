"""Agent：会话轮次、模型迭代、事实提交与计划执行。"""
from __future__ import annotations

import logging
import os
import time
import uuid
from concurrent.futures import Future, TimeoutError as FutureTimeoutError
from dataclasses import dataclass
from functools import partial
from typing import Callable

from agent.core.building_messages import build_assistant_message, build_tool_message, build_user_message
from agent.core.gateway.session_key import build_session_key
from agent.core.memory.memory_scope import build_memory_scope
from agent.core.memory.memory_trace import MemoryTurnTrace
from agent.core.model.request_context import RequestContextRecorder
from agent.core.perception.errors import AnchorCompactionError
from agent.types.action.policy import AssemblyPolicy
from agent.types.agent import AgentStatus
from agent.types.agent_loop import LoopConfig
from agent.types.channel import InboundEvent, SessionSource
from agent.types.conversation import Message, Session, SessionReset, TurnResult
from agent.types.memory.source import TurnRecord
from agent.types.model_usage import normalized_usage
from agent.types.perception.trace import ModelCallSnapshot, response_metadata
from agent.types.tools import ToolInvocationContext

logger = logging.getLogger(__name__)

### 轮次内信息统计
@dataclass
class _TurnState:
    """一轮私有状态。只在 Agent 内传递，不进入 Gateway 或其他模块。"""

    session: Session
    scope: object
    session_key: str
    user_message: Message
    started: int
    memory_trace: MemoryTurnTrace
    policy: object = None
    memory_snapshot: object = None
    skill_snapshot: object = None
    turn_tools: object = None
    invocation: ToolInvocationContext | None = None
    result: TurnResult | None = None
    text_out: str = ""


class Agent:
    """完整执行一轮；消息运输和同会话排队仍由 Gateway 管理。"""

    def __init__(self, model, *, perception, tools, skills, trace, store,
                 memory=None, action=None, environment=None, config=None,
                 request_contexts=None, media_config=None):
        self.model = model
        self.perception = perception
        self.tools = tools
        self.skills = skills
        self.trace = trace
        self.store = store
        self.memory = memory
        self._action = action
        self.environment = environment
        self.config = config or LoopConfig()
        self.agent_id = self.config.agent_id
        self.media_config = media_config
        self.request_contexts = request_contexts if request_contexts is not None else RequestContextRecorder()

    @property
    def action(self):
        """执行控制由工具模块拥有，启动后读取同一份控制实例。"""
        return self._action if self._action is not None else self.tools.action

    def run_turn(self, session_key: str, event: InboundEvent, *, policy=None) -> TurnResult:
        """冻结本轮输入、执行模型与工具，并在返回前提交完整事实。"""
        state = self._prepare_turn(session_key, event, policy)
        try:
            try:
                with state.memory_trace.activate():
                    self._freeze_inputs(state, event)
                    limit = self.action.plan_iteration_limit(state.policy) if self.action is not None else None
                    state.result = self._iterate(state, iteration_limit=limit or self.config.max_iterations,
                                                 ephemeral_prompt=event.ephemeral_prompt)
                    state.text_out = state.result.final_text if state.result.completed else (
                        state.result.error or "处理失败，请稍后重试。")
            except Exception as exc:
                logger.exception("turn 执行失败 key=%s", session_key)
                if all(message.message_id != state.user_message.message_id for message in state.session.messages):
                    state.session.add_message(state.user_message)
                state.result = TurnResult(session_id=state.session.session_id, turn_id=state.user_message.turn_id,
                                          completed=False, error=str(exc))
                state.text_out = "处理失败，请稍后重试。"
            self._commit_turn(state)
            return state.result
        finally:
            if self.memory is not None:
                self.memory.activity(state.scope, running=False)

    def _prepare_turn(self, session_key, event, policy) -> _TurnState:
        """加载当前会话并创建本轮用户消息。"""

        ### 首先鉴权 ＋ 构建session
        session, scope = self._session_for(session_key, event.source)
        user_message = build_user_message(event)
        
        if policy is None and event.metadata.get("toolset"):
            policy = AssemblyPolicy(toolset=str(event.metadata["toolset"]))
        ### 如果是plan模式这一步 这一次turn是llm生成的 也就是event的来源
        if policy is not None and policy.plan_id:
            user_message.source_type = "system_injected"
        
        user_message.turn_id = uuid.uuid4().hex[:12]
        started = int(time.time() * 1000)
        memory_trace = MemoryTurnTrace(scope_key=scope.storage_key, session_id=session.session_id,
                                      started_at=started)
        memory_trace.bind(user_message.turn_id, user_message)
        if self.memory is not None:
            self.memory.activity(scope, running=True)
        return _TurnState(session=session, scope=scope, session_key=session_key, user_message=user_message,
                          started=started, memory_trace=memory_trace, policy=policy)

    def _freeze_inputs(self, state: _TurnState, event: InboundEvent) -> None:
        """冻结记忆、技能和工具，并把本轮用户消息写入会话。"""
        state.memory_snapshot = self.memory.freeze(
            state.scope, session_id=state.session.session_id, query=event.text or "",
        ) if self.memory is not None else None
        state.session.add_message(state.user_message)
        experience = state.memory_snapshot.render_experience() if state.memory_snapshot is not None else None
        ### 记忆自动召回 设定类别system_injected（作为message信息传入）
        if experience:
            state.session.add_message(Message(role="user", source_type="system_injected",content_text=experience, turn_id=state.user_message.turn_id))
        ### 记录轮次开始
        self.trace.emit("turn_start", state.user_message.turn_id, state.session, state.session_key,
                        user_text=state.user_message.content_text[:self.config.preview_chars],
                        message_count=state.session.message_count)
        logger.info("turn 开始 turn_id=%s session=%s", state.user_message.turn_id, state.session.session_id)
        
        state.skill_snapshot = self._freeze_skills(memory_scope=state.scope)
        ### ？ 这个字段何意味
        state.invocation = ToolInvocationContext(
            session_id=state.session.session_id, session_key=state.session_key, turn_id=state.user_message.turn_id,
            source_message_id=state.user_message.message_id, memory_scope=state.scope, skills=state.skill_snapshot,
            agent_id=self.agent_id, actor_id=event.source.user_id or "", role="user", channel=state.session.channel,
        )
        state.turn_tools = self.tools.bind(state.invocation, policy=state.policy)

    def _commit_turn(self, state: _TurnState) -> None:
        """保存事实。Store 在同一事务里核验动作、应用记忆并确认动作。"""
        result = state.result
        if not result.completed:
            self._mark_failed_turn_messages(state.session, state.user_message)
            self._append_error(state.session, state.text_out, result.turn_id)
        perception_turn = self.trace.perception.get(result.turn_id)
        status = "interrupted" if result.interrupted else "completed" if result.completed else "failed"
        turn = TurnRecord(
            turn_id=result.turn_id, session_id=state.session.session_id, status=status,
            user_message_id=state.user_message.message_id, started_at=state.started,
            finished_at=int(time.time() * 1000), error_text=result.error,
            memory_run=state.memory_trace.finish(
                status="succeeded" if result.completed else "interrupted" if result.interrupted else "failed",
                error=result.error),
            input_token_count=perception_turn.input_token_count if perception_turn is not None else None,
            output_token_count=perception_turn.output_token_count if perception_turn is not None else None,
        )
        try:
            self.store.commit_turn(state.session, turn, scope=state.scope, perception=perception_turn)
        except Exception as exc:
            logger.exception("commit_turn 失败 turn_id=%s", result.turn_id)
            result.persistence_error = str(exc)
            if any(call.turn_id == result.turn_id and call.pending_mutation is not None for call in state.session.tool_calls):
                result.error = "memory_write_failed"
                state.text_out = "记忆写入失败，本轮修改未保存。请重试。"
        else:
            self.trace.perception.finish(result.turn_id)
            self._after_commit(turn, state.skill_snapshot, state.turn_tools)
        result.final_text = state.text_out or ""

    def reset_session(self, session_key: str, source: SessionSource) -> SessionReset:
        session, scope = self._session_for(session_key, source)
        reset = self.store.close_and_reset(session_key, session, scope=scope,
                                           channel=source.channel, author_id=source.user_id or "")
        # 事务 commit 成功后才对 closed_session 触发 session_end hook
        if self.memory is not None:
            self.memory.on_session_end(reset.closed_session)
        return reset

    def create_plan(self, plan, source: SessionSource):
        if self.action is None:
            raise ValueError("计划执行需要 action")
        scope = build_memory_scope(source)
        return self.action.create_plan(plan, scope_key=scope.storage_key,
                                       actor_id=scope.user_id or "", agent_id=self.agent_id)

    def run_plan(self, plan_id: str, source: SessionSource, *,
                 enqueue_turn: Callable[[Callable[[], TurnResult]], Future[TurnResult]]):
        """协调线程逐段入队，等待期间不持有会话槽或轮次工作线程。"""
        action = self.action
        if action is None:
            raise ValueError("计划执行需要 action")
        key = build_session_key(source, agent_id=self.agent_id)
        scope = build_memory_scope(source)

        def run_step(step, segment, prompt, policy):
            event = InboundEvent(text=prompt, source=source)
            future = enqueue_turn(partial(self.run_turn, key, event, policy=policy))
            interval = action.renewal_interval
            while True:
                try:
                    return future.result(timeout=interval)
                except FutureTimeoutError:
                    if future.done():
                        return future.result()
                    action.renew_step(plan_id, step.step_id, step.lease_token)

        return action.run_plan(plan_id, run_step, scope_key=scope.storage_key,
                               actor_id=scope.user_id or "", agent_id=self.agent_id)

    def describe(self) -> AgentStatus:
        return AgentStatus(
            agent_id=self.agent_id, sessions=tuple(self.store.list_sessions()),
            memory=self.memory is not None, action=self.action is not None,
            storage="sqlite", database=str(self.store.db.path),
            model=getattr(self.model, "name", "unknown"),
            tools=tuple(self.tools.list_tools()),
            skills=tuple(self.skills.list_skills()) if self.skills is not None else (),
        )

    def _session_for(self, session_key, source):
        scope = build_memory_scope(source)
        session = self.store.get_or_create(session_key, scope=scope, channel=source.channel,author_id=source.user_id or "")
        return session, scope

    def _after_commit(self, turn, skill_snapshot, turn_tools):
        if self.memory is not None:
            try:
                self.memory.after_commit(turn)
            except Exception:
                logger.exception("Memory reviewer notify 失败 turn_id=%s", turn.turn_id)
        if self.environment is not None:
            try:
                self.environment.capture(
                    session_id=turn.session_id, turn_id=turn.turn_id, cwd=os.getcwd(),
                    model_name=getattr(self.model, "model_name", None),
                    system_prompt_text=self.perception.prompts.system_prompt,
                    tool_schemas=list(turn_tools.snapshot.schemas) if turn_tools is not None else [],
                    skill_versions={ref.name: ref.content_hash for ref in skill_snapshot.selected} if skill_snapshot is not None else {},
                )
            except Exception:
                logger.exception("env snapshot 失败 turn_id=%s", turn.turn_id)

    @staticmethod
    def _append_error(session: Session, text: str, turn_id: str) -> Message:
        message = build_assistant_message(text)
        message.status = "failed"
        message.source_type = "gateway_generated"
        message.turn_id = turn_id
        return session.add_message(message)

    @staticmethod
    def _mark_failed_turn_messages(session: Session, user_msg: Message) -> None:
        for message in session.messages:
            if message.seq_id > user_msg.seq_id:
                message.status = "failed"
                message.source_type = "failed_turn_partial"

    ## retry适合网络波动  对于有error的 一部分是阻止二次尝试 + 工具出错的熔断工具并返回工具错误信息 + 参数错误的传出工具提示的错误信息
    def _chat_with_retry(self, messages: list[dict], *, tool_schemas=None, turn_id=None, iteration=None, output_token_limit=None,
                         memory_trace=None, memory_snapshot=None, memory_tool_calls=(), memory_tool_fact_ids=None):
        """仅针对主模型瞬时异常执行有限次数重试。"""
        from .model.media_messages import prepare_model_messages

        messages = prepare_model_messages(
            messages, supports_images=bool(getattr(self.model, "supports_images", False)), config=self.media_config
        )
        # ACTION-HOOK-03：think 前使用当前 turn 筛选 schema；[] 不回退成全部工具。
        tools = tool_schemas
        last_error: Exception | None = None
        for attempt in range(self.config.model_retries + 1):
            started = time.time()
            response = None
            error = None
            memory_request_id = None
            try:
                if memory_trace is not None:
                    memory_request_id = memory_trace.request(messages, iteration=iteration, attempt=attempt + 1,
                        snapshot=memory_snapshot, tool_calls=memory_tool_calls, tool_fact_ids=memory_tool_fact_ids)
                options = {"max_tokens": output_token_limit} if output_token_limit is not None else {}
                ## 记录对应的传入上下文
                ### TODO：这里也应该把传入的文件一起传入
                with self.request_contexts.capture(turn_id=turn_id, iteration=iteration, attempt=attempt + 1,
                        provider=getattr(self.model, "name", None), model=getattr(self.model, "model_name", None),
                        messages=messages, tools=tools or None, options=options):

                    ## 调用LLM生成回复和检验
                    response = self.model.chat(messages, tools=tools or None, **options)
                    if not (response.text or "").strip() and not response.tool_calls and response.finish_reason != "length":
                        raise RuntimeError("empty_model_response")
                return response
            except Exception as e:
                last_error = e
                error = str(e)
                logger.warning(
                    "模型调用失败（第 %d/%d 次）: %s", attempt + 1, self.config.model_retries + 1, e
                )
            finally:
                finished = time.time()
                usage = dict(response.usage or {}) if response is not None else {}
                input_tokens, output_tokens = normalized_usage(usage)
                if memory_trace is not None and memory_request_id is not None:
                    memory_trace.request_finished(memory_request_id, error=error)
                if turn_id is not None:
                    self.trace.perception.record_model_call(turn_id, iteration, ModelCallSnapshot(
                        attempt=attempt + 1, provider=getattr(self.model, "name", None),
                        model=getattr(self.model, "model_name", None), started_at=started,
                        finished_at=finished, duration_ms=max(0, int((finished - started) * 1000)),
                        usage=usage, input_token_count=input_tokens, output_token_count=output_tokens, error=error,
                        **response_metadata(response),
                    ))
            if attempt < self.config.model_retries:
                time.sleep(self.config.retry_backoff_seconds * (attempt + 1))
        raise last_error  # type: ignore[misc]

    def _iterate(self, state: _TurnState, *, ephemeral_prompt, iteration_limit):
        """执行上下文构建、主模型调用、工具回注和完成判定。"""
        session = state.session
        user_message = state.user_message
        invocation = state.invocation
        memory_snapshot = state.memory_snapshot
        skill_snapshot = state.skill_snapshot
        turn_tools = state.turn_tools
        memory_trace = state.memory_trace
        turn_id = user_message.turn_id
        session_key = state.session_key
        tool_snapshot = turn_tools.snapshot
        for iteration in range(1, iteration_limit + 1):
            # 唯一上下文主链：Perception 内部固定执行加载 → 分级 → 构建。
            try:
                perception_result = self.perception.build(
                    session,
                    snapshots=(memory_snapshot, skill_snapshot, tool_snapshot),
                    ephemeral_prompt=ephemeral_prompt,
                    trace_id=turn_id,
                    iteration=iteration,
                )
            except AnchorCompactionError as exc:
                self.trace.perception.record_failure(turn_id, iteration, "anchor_compaction_failed")
                logger.warning(
                    "turn Anchor 压缩失败 turn_id=%s code=%s detail=%s",
                    turn_id,
                    exc.code,
                    exc.detail,
                )
                self.trace.emit(
                    "turn_error", turn_id, session, session_key,
                    error="anchor_compaction_failed",
                    anchor_error_code=exc.code,
                )
                return TurnResult(
                    final_text=None, session_id=session.session_id,
                    turn_id=turn_id, completed=False,
                    error="anchor_compaction_failed",
                )
            except Exception:
                self.trace.perception.record_failure(turn_id, iteration, "context_build_failed")
                raise

            messages = perception_result.messages
            schemas = list(perception_result.tool_schemas)
            included_message_ids = set(perception_result.included_message_ids)

            self.trace.emit(
                "llm_request", turn_id, session, session_key,
                iteration=iteration, **perception_result.metrics.event_data(),
            )
            try:
                ## TODO：针对于不同的错误信息应该使用不同的 retry方法 
                response = self._chat_with_retry(messages, tool_schemas=schemas, turn_id=turn_id, iteration=iteration,
                    output_token_limit=perception_result.output_token_limit, memory_trace=memory_trace,
                    memory_snapshot=memory_snapshot if memory_snapshot is not None and invocation.memory_scope is not None
                        and memory_snapshot.scope.storage_key == invocation.memory_scope.storage_key
                        and memory_snapshot.session_id == session.session_id else None,
                    memory_tool_calls=session.tool_calls,
                    memory_tool_fact_ids=tuple(message.tool_call_id
                        for message in session.messages if message.role == "tool"
                        and message.message_id in included_message_ids))
                if self.memory is not None:
                    self.memory.record_exposure(
                        invocation, session, memory_snapshot, perception_result,
                        iteration=iteration,
                        after_seq=max((message.seq_id for message in session.messages), default=-1),
                        model_key=self.memory.model_key(self.model),
                    )

            except Exception as e:
                session.last_input_tokens = None
                logger.exception("模型调用最终失败 turn_id=%s", turn_id)
                self.trace.emit("turn_error", turn_id, session, session_key, error=str(e))

                return TurnResult(
                    final_text=None, session_id=session.session_id,
                    turn_id=turn_id, completed=False, error=f"模型调用失败: {e}",
                )

            self.trace.emit(
                "llm_response", turn_id, session, session_key,
                iteration=iteration,
                text_preview=response.text[:self.config.preview_chars],
                tool_calls=[{"name": tc.name, "arguments": tc.arguments} for tc in response.tool_calls],
                finish_reason=response.finish_reason,
                usage=response.usage,
            )


            if response.finish_reason == "length":
                # 截断载荷保留为失败事实，不执行未生成完的工具批次，也不伪装成终答。
                partial = build_assistant_message(response.text, response.tool_calls)
                partial.turn_id = turn_id
                partial.iteration = iteration
                self._set_latest_usage(session, response)
                partial.status = "failed"
                partial.finish_reason = response.finish_reason
                session.add_message(partial)
                self.trace.emit("turn_error", turn_id, session, session_key, error="model_output_truncated")
                return TurnResult(
                    final_text=response.text or None, session_id=session.session_id,
                    turn_id=turn_id, completed=False, error="model_output_truncated",
                )

            ## 判断是否工具调用
            if response.has_tool_calls:
                for request in response.tool_calls:
                    if not request.id:
                        request.id = uuid.uuid4().hex
                assistant_message = build_assistant_message(response.text, response.tool_calls)
                assistant_message.turn_id = turn_id
                assistant_message.iteration = iteration
                assistant_message.finish_reason = response.finish_reason
                self._set_latest_usage(session, response)
                session.add_message(assistant_message)
                # 工具模块返回执行事实，Agent 统一记录和回注。
                records = turn_tools.execute(response.tool_calls)
                for record in records:
                    session.tool_calls.append(record)
                    session.add_message(build_tool_message(record, config=self.perception.config))
                continue
            
            ## 记录当前结果messages
            ## 不需要 这里使用jev来判断对应的工具回复了 不需要定死类别
            assistant_message = build_assistant_message(response.text)
            assistant_message.turn_id = turn_id
            assistant_message.iteration = iteration
            assistant_message.finish_reason = response.finish_reason
            self._set_latest_usage(session, response)
            session.add_message(assistant_message)
            self.trace.emit(
                "turn_end", turn_id, session, session_key,
                final_text=response.text[:self.config.preview_chars],
                iterations=iteration,
            )
            logger.info("turn 完成 turn_id=%s 迭代=%d", turn_id, iteration)
            return TurnResult(
                final_text=response.text,
                session_id=session.session_id,
                turn_id=turn_id,
                completed=True,
            )

        fallback = "（抱歉，这个问题需要的推理步骤超出了我的上限，请换个问法或拆小一点再试。）"
        logger.warning("turn 超过最大迭代 turn_id=%s max=%d", turn_id, iteration_limit)
        fallback_message = build_assistant_message(fallback)
        fallback_message.turn_id = turn_id
        fallback_message.iteration = iteration_limit
        session.add_message(fallback_message)
        self.trace.emit("turn_error", turn_id, session, session_key, error="max_iterations")
        return TurnResult(
            final_text=fallback,
            session_id=session.session_id,
            turn_id=turn_id,
            completed=False,
            error="max_iterations",
        )

    def _freeze_skills(self, *, memory_scope):
        """本 turn 只冻结一次技能，后续迭代与 use_skill 都看这份快照。"""
        if self.skills is None:
            return None
        user_id = getattr(memory_scope, "user_id", None)
        return self.skills.freeze(user_id=user_id)

    def _set_latest_usage(self, session, response):
        session.last_input_tokens = normalized_usage(response.usage or {})[0]
