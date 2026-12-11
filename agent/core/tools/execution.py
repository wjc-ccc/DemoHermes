"""工具的一条内部执行流水线：授权、领取、调用、结算和发布。"""
from __future__ import annotations
import json
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextvars import copy_context
from agent.types.tools import ToolCallResult, tool_output
from agent.types.conversation import ToolCall
from agent.types.action.execution import GateDecision, ActionItem, ActionExecutionEvidence, digest


def _published_output(name, result):
    """落库的一份结果。成功且只有结构化字段时，补上给模型看的 text。"""
    output = dict(result.output) if isinstance(result.output, dict) else {}
    text = output.get("text") if isinstance(output.get("text"), str) else ""
    fields = {key: value for key, value in output.items() if key != "text"}
    if result.ok and not text and fields:
        from agent.core.prompt.renderers import render_tool_result
        text = render_tool_result(name, fields)
    output["text"] = text
    return output


class _ExecutionPipeline:
    def __init__(self, trace, *, catalog, ledger=None, config=None, policy_config=None, plan_guard=None):
        from agent.types.builtin_tools import ToolPolicyConfig
        self.trace, self.catalog = trace, catalog
        self.ledger, self.config = ledger, config
        self.policy_config = policy_config or ToolPolicyConfig()
        self.plan_guard = plan_guard
        self.worker_id = f"{os.getpid()}:{uuid.uuid4().hex}"
        self._active, self._lock, self._pool = set(), threading.Lock(), None
        if ledger is not None:
            from agent.core.action.guards.pre import PreGuard
            from agent.core.action.guards.post import PostGuard
            self.pre, self.post = PreGuard(catalog, ledger), PostGuard(catalog)
            self._pool = ThreadPoolExecutor(max_workers=config.max_read_workers, thread_name_prefix="action-tool")

    def execute(self, requests, invocation, context=None):
        if context is None:
            return tuple(self._handle_one(request, invocation, context) for request in requests)
        records, reads = [], []
        def flush():
            if reads:
                with ThreadPoolExecutor(max_workers=self.config.max_read_workers, thread_name_prefix="action-read") as pool:
                    pending = [pool.submit(copy_context().run, self._handle_one, req, invocation, context) for req in reads]
                    records.extend(future.result() for future in pending)
                reads.clear()
        for request in requests:
            entry = self.catalog.get(request.name)
            try:
                is_read = entry and self.catalog.policy_for(request.name, request.arguments).effect == "read"
            except TypeError:
                is_read = False
            if is_read:
                reads.append(request)
            else:
                flush()
                records.append(self._handle_one(request, invocation, context))
        flush()
        return tuple(records)

    def action_key(self, name, arguments, context, policy, call_id):
        if policy.effect == "read":
            identity = {"read_attempt": uuid.uuid4().hex}
        elif policy.idempotency == "keyed":
            identity = {field: arguments.get(field) for field in policy.key_fields}
        elif policy.idempotency == "idempotent":
            identity = arguments
        else:
            identity = {"call_id": call_id}
        return digest({"scope": context.scope_key, "tool": name, "operation": arguments.get("operation")
                       or arguments.get("action"), "identity": identity})

    def _handle_one(self, request, invocation, context):
        fact_id, started_at = uuid.uuid4().hex, time.time()
        self.trace.tool_start(request, invocation, fact_id)

        def publish(result, item=None, attempt=None, *, replayed=False):
            created_at = int(started_at * 1000)
            finished_at = int(time.time() * 1000)
            record = ToolCall(
                tool_call_id=fact_id, session_id=invocation.session_id,
                turn_id=invocation.turn_id, tool_name=request.name,
                arguments_json=request.arguments if isinstance(request.arguments, dict) else {},
                status="success" if result.ok else "error", created_at=created_at,
                finished_at=finished_at, duration_ms=max(0, finished_at - created_at),
                result_json=_published_output(request.name, result), error_text=result.error,
                provider_tool_call_id=request.id or fact_id,
                pending_mutation=result.pending_mutation,
                readback_reference=result.readback_reference,
            )
            if item is not None:
                record.provider_tool_call_id = request.id or attempt.tool_call_id
                record.action_evidence = ActionExecutionEvidence(
                    ledger_entry_id=item.entry_id, attempt_id=attempt.attempt_id, status=item.status,
                    effect_state=item.effect_state, publish_state=item.publish_state,
                    deferred_commit=item.phase == "prepared", lease_token=item.lease_token,
                    replayed=replayed, source_message_id=context.source_message_id,
                )
                record.effect_state = record.action_evidence.effect_state
            self.trace.tool_result(record, invocation)
            if request.name.startswith("memory_"):
                from agent.core.memory.memory_trace import trace_operation
                mutation = record.pending_mutation.model_dump(mode="json") if record.pending_mutation else None
                stored_result = json.loads(json.dumps(record.result_json, ensure_ascii=False)) if record.result_json is not None else None
                with trace_operation(request.name, inputs=dict(arguments=request.arguments,
                        source_ref="tool:" + fact_id), source_refs=("tool:" + fact_id,),
                        turn_ids=(invocation.turn_id,)) as evidence:
                    evidence.update(status="succeeded" if record.ok else "failed", error=record.error_text,
                        outputs=dict(result=stored_result, content=record.text, pending_mutation=mutation,
                                     source_ref="tool:" + record.tool_call_id))
            return record

        if context is None:
            return publish(self._dispatch_basic(request, invocation))
        from agent.core.action.storage.tool_store import ActionConflictError
        attempt = self.ledger.begin_attempt(request, context)
        entry = self.catalog.get(request.name)
        effective = request.arguments
        candidate = ActionItem(entry_id=uuid.uuid4().hex, idempotency_key=attempt.attempt_id, tool_name=request.name,
            scope_key=context.scope_key,
            context=context.model_dump(mode="json"), contract_hash=context.contract_hashes.get(request.name, ""),
            input_hash=digest(effective), requested_args=request.arguments, effective_args=effective,
            lease_owner=self.worker_id)
        try:
            if request.arguments_raw:
                parsed = json.loads(request.arguments_raw)
                if not isinstance(parsed, dict) or parsed != request.arguments:
                    raise ValueError("invalid_argument_syntax")
            decision = self.pre.check(request.name, request.arguments, context, preliminary=True)
            if decision.verdict == "accept":
                effective = decision.effective_value
                policy = self.catalog.policy_for(request.name, effective)
                key = self.action_key(request.name, effective, context, policy, attempt.tool_call_id)
                resource_ref, version = entry.action_contract.adapter.resource(effective, context)
                candidate = candidate.model_copy(update={"idempotency_key": key,
                    "operation": effective.get("operation") or effective.get("action") or "",
                    "contract_version": policy.contract_version, "effect": policy.effect,
                    "effective_args": effective, "input_hash": digest(effective),
                    "resource_ref": resource_ref, "resource_version": version})
                existing = self.ledger.get_by_key(key) if policy.effect != "read" else None
                decision = self.pre.check(request.name, request.arguments, context,
                                          replay=bool(existing and existing.effect_state == "succeeded"))
                if decision.verdict == "accept" and decision.effective_value != effective:
                    decision = GateDecision(verdict="block", layer="pre", reasons=("effective_arguments_changed",))
        except (ValueError, TypeError) as exc:
            decision = GateDecision(verdict="block", layer="syntax", reasons=(str(exc),))
        if decision.verdict != "accept":
            candidate = candidate.model_copy(update={"pre_decision": decision.model_dump(mode="json")})
            item = self.ledger.block(candidate, attempt, ",".join(decision.reasons))
            return publish(ToolCallResult(ok=False, error=",".join(decision.reasons)), item, attempt)
        candidate = candidate.model_copy(update={"pre_decision": decision.model_dump(mode="json")})
        try:
            item, owner = self.ledger.reserve(candidate, attempt,
                max_calls=context.toolset.max_calls.get(request.name, policy.max_calls_per_turn),
                max_attempts=1 if policy.idempotency == "non_idempotent" else policy.max_attempts,
                lease_ms=max(self.config.lease_ms, int(policy.timeout_s * 1000)),
                validate_context=(lambda conn: self.plan_guard(conn, context)) if self.plan_guard else None)
        except ActionConflictError as exc:
            item = self.ledger.block(candidate, attempt, str(exc))
            return publish(ToolCallResult(ok=False, error=str(exc)), item, attempt)
        if not owner:
            if item.effect_state == "succeeded":
                result, item = self.revalidate_publication(item, context, policy)
                return publish(result, item, attempt, replayed=True)
            if item.phase == "prepared" and item.context.get("invocation", {}).get("turn_id") == context.turn_id:
                return publish(ToolCallResult(ok=True, output=tool_output("修改已暂存，等待本轮提交。")), item, attempt, replayed=True)
            return publish(ToolCallResult(ok=False, error="unknown" if item.effect_state == "unknown" else "in_flight"), item, attempt, replayed=True)
        result, item = self._dispatch_action(request, context, item, attempt, policy, effective)
        return publish(result, item, attempt)

    def _dispatch_basic(self, request, invocation):
        if self.catalog is None:
            return ToolCallResult(ok=False, error="当前 Agent 未配置任何工具")
        tool = self.catalog.get(request.name)
        if tool is None:
            return ToolCallResult(ok=False, error=f"工具不存在: {request.name}（可用: {self.catalog.list_tools()}）")
        if request.arguments_raw:
            try:
                parsed = json.loads(request.arguments_raw)
                if not isinstance(parsed, dict) or parsed != request.arguments:
                    return ToolCallResult(ok=False, error="invalid_argument_syntax")
            except (ValueError, TypeError):
                return ToolCallResult(ok=False, error="invalid_argument_syntax")
        try:
            return tool.execute(request.arguments or {}, context=invocation)
        except Exception as exc:
            import logging
            logging.getLogger(__name__).exception("工具执行异常 tool=%s", request.name)
            return ToolCallResult(ok=False, error=f"工具执行异常: {exc}")

    def _dispatch_action(self, request, context, item, attempt, policy, effective):
        key = item.idempotency_key
        entry = self.catalog.get(request.name)
        with self._lock:
            self._active.add(item.entry_id)
        future = self._pool.submit(copy_context().run, entry.action_contract.adapter.invoke, effective, context, idempotency_key=key)
        try:
            raw = future.result(timeout=policy.timeout_s)
        except TimeoutError:
            uncertain = self.ledger.update(item, changes={"effect_state": "failed" if policy.effect == "read" else "unknown"},
                event_type="timeout", evidence={"attempt_id": attempt.attempt_id})
            if policy.effect == "read":
                self.ledger.release(uncertain)
            self.ledger.finish_attempt(attempt, entry_id=item.entry_id, state=uncertain.effect_state,
                                       reason="timeout", admitted=True)
            # 迟到结果仍记证据。写动作占用不会因为 timeout/lease 到期而直接释放。
            future.add_done_callback(lambda finished: self._late(finished, item.entry_id, item.lease_token,
                                                               attempt, context, effective, policy))
            return ToolCallResult(ok=False, error=uncertain.effect_state + ":timeout"), uncertain
        except Exception as exc:
            with self._lock:
                self._active.discard(item.entry_id)
            failed = self.ledger.update(item, changes={"effect_state": "failed" if policy.effect == "read" else "unknown"},
                                        event_type="exception", evidence={"error": str(exc)})
            if policy.effect == "read":
                self.ledger.release(failed)
            self.ledger.finish_attempt(attempt, entry_id=item.entry_id, state=failed.effect_state, reason=str(exc), admitted=True)
            return ToolCallResult(ok=False, error=failed.effect_state + ":" + str(exc)), failed
        with self._lock:
            self._active.discard(item.entry_id)
        result, item = self.settle(item, raw, context, effective, policy)
        self.ledger.finish_attempt(attempt, entry_id=item.entry_id, state=item.status, admitted=True)
        if result.ok and policy.effect == "read":
            for ref, observed in entry.action_contract.adapter.observations(raw, effective, context):
                self.ledger.observe(attempt, context, ref, observed)
        return result, item

    def settle(self, item, raw, context, effective, policy):
        if not isinstance(raw, ToolCallResult):
            item = self.ledger.update(item, changes={"effect_state": "failed" if policy.effect == "read" else "unknown"},
                                      event_type="invalid_tool_result")
            return ToolCallResult(ok=False, error="invalid_tool_result"), item
        deferred = policy.deferred_commit and raw.ok
        state = "started" if deferred else ("succeeded" if raw.ok else (
            "unknown" if policy.effect == "external" and not (raw.output).get("confirmed_no_effect") else "failed"))
        # 先记录外部事实，再决定发布，POST 出错不能抹掉成功。
        item = self.ledger.update(item, changes={"effect_state": state, "phase": "prepared" if deferred else "finished",
            "raw_output": self._stored(raw, policy), "external_ref": (raw.output).get("external_ref"),
            "lease_expires_at": item.lease_expires_at if deferred else None}, event_type="tool_returned")
        result, item = self._publication(item, raw, context, policy, event_type="post_decision")
        if not deferred and item.effect_state not in {"started", "unknown"}:
            self.ledger.release(item)
        return result, item

    def _stored(self, result, policy):
        value = result.model_dump(mode="json")
        if policy.effect == "read" and len(json.dumps(value, ensure_ascii=False)) > self.policy_config.artifact_threshold_chars:
            return {"ok": result.ok, "output": tool_output("读取证据已记录", output_hash=digest(value)), "error": result.error}
        return value

    @staticmethod
    def replay(item):
        if item.publish_state == "blocked" or item.publishable_output is None:
            return ToolCallResult(ok=False, error="blocked_post")
        result = ToolCallResult.model_validate(item.publishable_output)
        if item.compensation_state == "succeeded":
            result = result.with_text("原动作已成功执行，之后已完成补偿。")
        if result.pending_mutation is not None:
            # 成功动作的回放不得再次交出可提交的修改指令。
            result = result.model_copy(update={"pending_mutation": None}).with_text("该卡片修改已经提交。")
        return result

    def _publication(self, item, raw, context, policy, *, event_type):
        try:
            decision = self.post.check(item.tool_name, raw, context)
            published = ToolCallResult.model_validate(decision.effective_value) if decision.verdict == "accept" else None
        except Exception as exc:
            decision = GateDecision(verdict="block", layer="post", reasons=("post_guard_error",), detail=str(exc))
            published = None
        item = self.ledger.update(item, changes={"post_decision": decision.model_dump(mode="json"),
            "publish_state": "blocked" if published is None else ("accepted" if published == raw else "redacted"),
            "publishable_output": self._stored(published, policy) if published else None}, event_type=event_type)
        return published or ToolCallResult(ok=False, error="blocked_post:" + ",".join(decision.reasons)), item

    def revalidate_publication(self, item, context, policy):
        _, item = self._publication(item, ToolCallResult.model_validate(item.raw_output), context, policy,
                                    event_type="publication_revalidated")
        return self.replay(item), item

    def _late(self, future, entry_id, token, attempt, context, effective, policy):
        try:
            raw = future.result()
            current = self.ledger.get(entry_id)
            if current and current.lease_token == token and current.effect_state == "unknown":
                self.settle(current, raw, context, effective, policy)
            elif current:
                self.ledger.update(current, changes={}, event_type="late_result", evidence={"attempt_id": attempt.attempt_id})
        except Exception:
            # 迟到异常无法证明副作用失败，保留 UNKNOWN。
            pass
        finally:
            with self._lock:
                self._active.discard(entry_id)

    def is_active(self, entry_id):
        with self._lock:
            return entry_id in self._active

    def stop(self):
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)

