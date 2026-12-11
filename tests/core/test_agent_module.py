"""完整 Agent 入口的提交、部分原文和计划插话回归。"""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import time
from types import SimpleNamespace

from agent.core.gateway.session_key import build_session_key
from agent.types.action.plan import Plan, PlanStep
from agent.types.action.policy import AssemblyPolicy
from agent.types.channel import InboundEvent, SessionSource
from agent.types.model import ModelResponse, ToolCallRequest
from tests.agent_fakes import make_agent, make_gateway


def test_commit_failure_keeps_model_answer_and_does_not_notify(session_store):
    observed = []

    class Memory:
        def activity(self, scope, *, running):
            observed.append(running)

        def freeze(self, scope, *, session_id, query):
            return None

        def record_exposure(self, *args, **kwargs):
            pass

        def model_key(self, model):
            return "fixture"

        def after_commit(self, turn):
            raise AssertionError("提交失败不能发提炼通知")

    model = SimpleNamespace(chat=lambda *args, **kwargs: ModelResponse(text="完整答案"))
    agent = make_agent(model=model, store=session_store, memory=Memory())
    session_store.commit_turn = lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("disk unavailable"))
    source = SessionSource(user_id="owner")
    result = agent.run_turn(build_session_key(source), InboundEvent(text="问题", source=source))
    assert result.final_text == "完整答案"
    assert result.persistence_error == "disk unavailable"
    assert observed == [True, False]


def test_plan_waits_outside_turn_pool_and_allows_message_and_reset_between_segments(session_store):
    entered, release, renewed = Event(), Event(), Event()
    order, child_results = [], []
    source = SessionSource(channel="cli", chat_id="chat", user_id="owner")

    class Model:
        def chat(self, messages, **kwargs):
            text = next(message["content"] for message in reversed(messages) if message["role"] == "user")
            if text == "segment-1":
                entered.set()
                assert release.wait(5)
            order.append(text)
            return ModelResponse(text=text)

    class Action:
        renewal_interval = 0.01

        def plan_iteration_limit(self, policy):
            return 1

        def renew_step(self, plan_id, step_id, token):
            assert (plan_id, step_id, token) == ("plan", "step", "lease")
            renewed.set()

        def run_plan(self, plan_id, run_step, **identity):
            step = PlanStep(step_id="step", goal="执行", lease_token="lease")
            for index in (1, 2):
                policy = AssemblyPolicy(plan_id=plan_id, step_id="step", segment_id=str(index), step_lease_token="lease")
                result = run_step(step, None, f"segment-{index}", policy)
                assert result.completed and not result.persistence_error
                assert session_store.executions.get_turn(result.turn_id) is not None
                child_results.append(result)
            return Plan(plan_id=plan_id, goal="执行", scope_key=identity["scope_key"],
                        actor_id=identity["actor_id"], status="done", steps=())

    agent = make_agent(model=Model(), store=session_store, action=Action())
    gateway = make_gateway(agent=agent, workers=1)
    gateway.start()
    try:
        with ThreadPoolExecutor(max_workers=1) as coordinator:
            plan = coordinator.submit(gateway.run_plan, "plan", source)
            assert entered.wait(3)
            gateway.submit(InboundEvent(text="插入普通消息", source=source))
            gateway.submit(InboundEvent(text="/new", source=source))
            deadline = time.monotonic() + 3
            while gateway.status()["turns"]["queued"] < 2 and time.monotonic() < deadline:
                time.sleep(0.005)
            assert gateway.status()["turns"]["queued"] == 2
            assert renewed.wait(2)
            release.set()
            assert plan.result(timeout=5).status == "done"
    finally:
        release.set()
        gateway.stop()
    assert order == ["segment-1", "插入普通消息", "segment-2"]
    assert child_results[0].session_id != child_results[1].session_id
    active = session_store.find(build_session_key(source))
    assert active.messages[0].source_type == "system_injected"


def test_truncated_raw_output_is_committed_without_executing_partial_tools(session_store):
    model = SimpleNamespace(chat=lambda *args, **kwargs: ModelResponse(
        text="模型未完成的原始文本", finish_reason="length",
        tool_calls=[ToolCallRequest(id="partial", name="unknown", arguments={})]))
    agent = make_agent(model=model, store=session_store)
    source = SessionSource(user_id="owner")
    result = agent.run_turn(build_session_key(source), InboundEvent(text="问题", source=source))
    assert not result.completed and result.final_text == "model_output_truncated"
    stored = session_store.get_session(result.session_id)
    partial = next(message for message in stored.messages if message.source_type == "failed_turn_partial")
    assert partial.content_text == "模型未完成的原始文本" and partial.status == "failed"
    assert stored.tool_calls == []
