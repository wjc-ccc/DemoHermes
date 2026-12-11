import time
from concurrent.futures import ThreadPoolExecutor
from agent.types.action.config import ActionConfig
from agent.types.action.execution import GateDecision, now_ms
from agent.types.action.policy import Toolset
from agent.core.action.runtime import ActionRuntime
from agent.types.action.policy import AssemblyPolicy
from agent.types.model import ToolCallRequest
from conftest import context, payment


def test_pre_rejects_hidden_tools_and_extra_fields(bank_runtime):
    bank, _, runtime = bank_runtime
    ctx = context(runtime)
    bad = payment(kind="forged")
    call = ctx.execute((bad,))[0]
    assert not call.ok and "invalid_arguments" in call.error_text
    forged = payment(_scope="another-user")
    assert "internal_argument_forbidden" in ctx.execute((forged,))[0].error_text
    missing = ToolCallRequest(id="missing", name="memory_edit", arguments={})
    assert "tool_not_in_toolset" in ctx.execute((missing,))[0].error_text
    assert bank.calls == 0


def test_same_business_action_is_deduped_across_turns_and_contract_versions(bank_runtime):
    bank, _, runtime = bank_runtime
    first = context(runtime).execute((payment(), payment()))
    assert all(call.ok for call in first) and bank.calls == 1
    entry = runtime.catalog.get("fake_pay")
    entry.action_contract.policy = entry.action_contract.policy.model_copy(update={"contract_version": "2"})
    replay = context(runtime).execute((payment(),))[0]
    assert replay.ok and bank.calls == 1
    conflict = context(runtime).execute((payment(amount=200),))[0]
    assert "idempotency_parameter_conflict" in conflict.error_text and bank.calls == 1


def test_concurrent_claim_and_resource_conflict(bank_runtime):
    bank, _, runtime = bank_runtime
    bank.delay = 0.08
    contexts = (context(runtime), context(runtime))
    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = tuple(pool.map(lambda ctx: ctx.execute((payment(),))[0], contexts))
    assert bank.calls == 1 and sum(call.ok for call in calls) >= 1


def test_timeout_remains_unknown_until_late_confirmation(bank_runtime):
    bank, _, runtime = bank_runtime
    entry = runtime.catalog.get("fake_pay")
    entry.action_contract.policy = entry.action_contract.policy.model_copy(update={"timeout_s": 0.01})
    ctx = context(runtime)
    # 保持银行尚未入账，直到 UNKNOWN 和禁止重试的断言完成。
    with bank.lock:
        call = ctx.execute((payment(),))[0]
        entry_id = call.action_evidence.ledger_entry_id
        assert "unknown" in call.error_text and runtime.ledger.get(entry_id).effect_state == "unknown"
        assert not context(runtime).execute((payment(),))[0].ok
    deadline = time.monotonic() + 3
    while runtime.ledger.get(entry_id).effect_state != "succeeded" and time.monotonic() < deadline:
        time.sleep(0.01)
    assert runtime.ledger.get(entry_id).effect_state == "succeeded" and bank.calls == 1


def test_restart_queries_external_success_and_not_found_stays_unknown(bank_runtime):
    bank, storage, runtime = bank_runtime
    bank.lose_response = True
    call = context(runtime).execute((payment(),))[0]
    item = runtime.ledger.get(call.action_evidence.ledger_entry_id)
    runtime.ledger.update(item, changes={"lease_expires_at": 0}, event_type="crashed")
    restarted = ActionRuntime(storage.db, runtime.catalog, config=runtime.config)
    try:
        assert restarted.recover()[0].effect_state == "succeeded"
        assert context(restarted).execute((payment(),))[0].ok and bank.calls == 1
    finally:
        restarted.stop()


def test_post_block_preserves_success_and_does_not_pay_again(bank_runtime):
    bank, _, runtime = bank_runtime
    runtime.catalog.get("fake_pay").action_contract.post_guards = (lambda raw, ctx: GateDecision(
        verdict="block", layer="post", reasons=("receipt_not_publishable",)),)
    first = context(runtime).execute((payment(),))[0]
    item = runtime.ledger.get(first.action_evidence.ledger_entry_id)
    assert item.status == "blocked_post" and item.effect_state == "succeeded"
    assert not context(runtime).execute((payment(),))[0].ok
    assert bank.calls == 1


def test_approval_is_bound_to_current_resource_and_pre_runs_again(bank_runtime):
    bank, _, runtime = bank_runtime
    entry = runtime.catalog.get("fake_pay")
    entry.action_contract.policy = entry.action_contract.policy.model_copy(update={"requires_approval": True})
    blocked = context(runtime).execute((payment(),))[0]
    runtime.approve(blocked.action_evidence.ledger_entry_id, actor_id="owner", expires_at=now_ms() + 10000)
    bank.version = "2"
    assert "approval_required" in context(runtime).execute((payment(),))[0].error_text
    assert bank.calls == 0


def test_contract_drift_and_call_budget(bank_runtime):
    bank, _, runtime = bank_runtime
    ctx = context(runtime)
    entry = runtime.catalog.get("fake_pay")
    entry.action_contract.policy = entry.action_contract.policy.model_copy(update={"implementation_version": "2"})
    assert "contract_drift" in ctx.execute((payment(),))[0].error_text
    runtime.toolsets["default"] = Toolset(tools=runtime.catalog.names(), max_risk="high", max_calls={"fake_pay": 1})
    ctx = context(runtime)
    calls = ctx.execute((payment(), payment(obligation_id="E0012")))
    assert calls[0].ok and "call_budget_exhausted" in calls[1].error_text


def test_replay_applies_new_post_policy_without_new_side_effect(bank_runtime):
    bank, _, runtime = bank_runtime
    assert context(runtime).execute((payment(),))[0].ok
    def redact(raw, ctx):
        output = raw.model_dump(mode="json")
        output["output"] = {"text": "已付款，回执已遮蔽", "amount": raw.output["amount"]}
        return GateDecision(verdict="accept", layer="post", effective_value=output)
    runtime.catalog.get("fake_pay").action_contract.post_guards = (redact,)
    replay = context(runtime).execute((payment(),))[0]
    item = runtime.ledger.get(replay.action_evidence.ledger_entry_id)
    assert replay.ok and "external_ref" not in replay.result_json
    assert "external_ref" in item.raw_output["output"] and item.publish_state == "redacted" and bank.calls == 1


def test_not_found_does_not_authorize_a_retry(bank_runtime):
    bank, _, runtime = bank_runtime
    bank.lose_response = True
    call = context(runtime).execute((payment(),))[0]
    item = runtime.ledger.get(call.action_evidence.ledger_entry_id)
    runtime.ledger.update(item, changes={"lease_expires_at": 0}, event_type="crashed")
    bank.receipts.clear()
    assert runtime.recover()[0].effect_state == "unknown"
    assert not context(runtime).execute((payment(),))[0].ok and bank.calls == 1


def test_pre_records_requested_and_effective_arguments_separately(bank_runtime):
    bank, _, runtime = bank_runtime
    def normalize(values, ctx, *, replay=False, preliminary=False):
        return GateDecision(verdict="accept", layer="pre", effective_value={**values, "amount": min(values["amount"], 100)})
    runtime.catalog.get("fake_pay").action_contract.pre_guards = (normalize,)
    call = context(runtime).execute((payment(amount=105),))[0]
    item = runtime.ledger.get(call.action_evidence.ledger_entry_id)
    assert call.ok and item.requested_args["amount"] == 105 and item.effective_args["amount"] == 100
    assert next(iter(bank.receipts.values()))["amount"] == 100

