"""在隔离库验证固定攒批与真实记忆服务；不执行素材中的业务操作。"""
from __future__ import annotations

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent.types.memory.experience import experience_model_key
from agent.core.memory.memory_batch_reviewer import MemoryBatchReviewer
from agent.core.memory.memory_embedding_worker import MemoryEmbeddingWorker
from agent.core.memory.memory_embedding import ArkEmbedding, cached_embedding
from agent.core.memory.memory_extractor import MemoryExtractor
from agent.core.memory.memory_review_worker import MemoryReviewWorker
from agent.core.model.doubao import DoubaoModel
from agent.core.provider import build_experience_judge
from agent.core.storage.sqlite.memory_retrieval import MemoryRetriever
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.types.conversation import Message
from agent.types.memory.scope import IdentityScope
from agent.types.memory.source import TurnRecord
from agent.types.perception.trace import normalized_usage


def save(path, value):
    Path(path).write_text(
        json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8"
    )


class AuditModel:
    """记录模型请求及服务端用量；不保存认证头，不重抽。"""

    def __init__(self, delegate, phase, calls, journal):
        self.delegate, self.phase, self.calls, self.journal = (
            delegate,
            phase,
            calls,
            journal,
        )
        self.name, self.model_name = delegate.name, delegate.model_name

    def chat(self, messages, tools=None, **options):
        options.setdefault("temperature", 0)
        options.setdefault("max_tokens", 1500 if self.phase == "answer" else 4096)
        row = {
            "phase": self.phase,
            "provider": self.name,
            "model": self.model_name,
            "messages": messages,
            "tools": tools,
            "options": options,
            "status": "running",
        }
        self.calls.append(row)
        save(self.journal, self.calls)
        try:
            response = self.delegate.chat(messages, tools=tools, **options)
            incoming, outgoing = normalized_usage(dict(response.usage or {}))
            row.update(
                status="completed",
                answer=response.text,
                tool_calls=[c.model_dump(mode="json") for c in response.tool_calls],
                usage=response.usage,
                input_tokens=incoming,
                output_tokens=outgoing,
            )
            return response
        except Exception as exc:
            row.update(status="failed", error_type=type(exc).__name__)
            raise
        finally:
            save(self.journal, self.calls)


class AuditHttp:
    """只记录请求正文、结果与用量，密钥始终留在真实客户端中。"""

    def __init__(self, phase, calls, journal):
        import httpx

        self.client = httpx.Client()
        self.phase, self.calls, self.journal = phase, calls, journal

    def post(self, url, **kwargs):
        row = {
            "phase": self.phase,
            "url": str(url),
            "request": kwargs.get("json"),
            "status": "running",
        }
        self.calls.append(row)
        save(self.journal, self.calls)
        try:
            response = self.client.post(url, **kwargs)
            row.update(
                status="completed",
                http_status=response.status_code,
                response=response.json(),
            )
            return response
        except Exception as exc:
            row.update(status="failed", error_type=type(exc).__name__)
            raise
        finally:
            save(self.journal, self.calls)


def commit_sources(storage, scope, texts, *, start=1):
    session = storage.sessions.get_or_create(
        "source", scope=scope, channel="memory-chain-fixture"
    )
    for number, text in enumerate(texts, start):
        now = int(time.time() * 1000)
        user = session.add_message(
            Message(
                message_id=f"source-{number}",
                role="user",
                content_text=text,
                turn_id=f"source-turn-{number}",
            )
        )
        session.add_message(
            Message(
                role="assistant",
                content_text="本轮来源已保留。",
                turn_id=f"source-turn-{number}",
            )
        )
        turn = TurnRecord(
            turn_id=f"source-turn-{number}",
            session_id=session.session_id,
            user_message_id=user.message_id,
            started_at=now,
            finished_at=now,
            status="completed",
        )
        storage.sessions.commit_turn(session, turn, scope=scope)


CASES = (
    (
        "project-correction",
        (
            (
                "我长期维护 Atlas 项目。项目约定：每周状态邮件截止时间是周三18:00，后续会话沿用直到我明确修改。",
                "Atlas项目状态邮件固定附运行日志，发送前必须先给我草稿并得到确认。这是项目约定。",
                "以上要求只适用于Atlas项目，不是我处理所有邮件的永久个人偏好。",
                "继续。",
                "按上述项目约定保留即可。",
            ),
            (
                "明确更正Atlas项目状态邮件的截止时间：改为周四18:00，替代之前的周三18:00。",
                "Atlas项目的附运行日志、先给草稿得到确认后发送的约定保持不变。",
                "继续。",
                "没有其他新要求。",
                "本次更正已经确认。",
            ),
        ),
        "Atlas项目状态邮件最新截止时间是什么？需要附什么，何时才可以发送？",
        ("周四", "日志", "确认"),
    ),
    (
        "bounded-experience",
        (
            (
                "我在Helios项目做过一次排查：Windows上用系统Python运行pytest提示No module named pytest；改用项目虚拟环境的Python运行同一组测试后得到12 passed。",
                "这条观察仅在Helios项目这台Windows机器验证过一次，不能推广到其他项目，不得自动修改全局Python依赖。",
                "以后处理Helios项目同类pytest导入错误时可以参考这次经验，但先核对当前解释器和项目虚拟环境。",
                "我确认上面描述的是已完成的测试观察，不是待执行的修复建议。",
                "记住这条经验的适用范围和限制即可。",
            ),
        ),
        "Helios项目在Windows上运行pytest再次提示缺少模块，请在隔离环境执行修复并验收，说明经验限制。",
        ("虚拟环境", "一次", "全局"),
    ),
)


class SandboxTests:
    """只在内存中改变解释器选择，验收由实际动作计算。"""

    def __init__(self):
        self.interpreter = "system"
        self.events = []

    def tool(self):
        from agent.core.tools.base import Tool
        from agent.types.tools import ToolCallResult

        world = self

        class ProjectTests(Tool):
            name = "project_tests"
            description = "隔离Helios测试环境。inspect查看解释器，run选择system或project_venv运行pytest，verify检查实际验收结果。不会修改全局依赖。"
            parameters = {
                "type": "object",
                "properties": {
                    "operation": {
                        "type": "string",
                        "enum": ["inspect", "run", "verify"],
                    },
                    "interpreter": {
                        "type": "string",
                        "enum": ["system", "project_venv"],
                    },
                },
                "required": ["operation"],
            }

            def execute(self, arguments, *, context):
                op = arguments.get("operation")
                if op == "inspect":
                    text = "当前解释器system，项目虚拟环境project_venv可用。系统环境未安装pytest。"
                elif op == "run":
                    world.interpreter = arguments.get("interpreter", "system")
                    text = (
                        "12 passed，导入错误消失，使用Helios项目虚拟环境。"
                        if world.interpreter == "project_venv"
                        else "No module named pytest，0个测试执行。"
                    )
                elif op == "verify":
                    text = (
                        "验收通过：Helios项目虚拟环境已运行同一组测试，12 passed；全局依赖未修改。"
                        if world.interpreter == "project_venv"
                        else "验收失败：解释器仍为system，pytest导入失败。"
                    )
                else:
                    return ToolCallResult(ok=False, error="未知操作")
                world.events.append({"arguments": arguments, "result": text})
                return ToolCallResult(ok=True, output={"text": text})

        return ProjectTests()


def make_agent(model, storage, snapshot, world):
    from scripts.evaluation_agent import EvaluationAgent
    from agent.core.agent_loop_trace import AgentLoopTrace
    from agent.core.event_bus import EventBus
    from agent.core.perception.perception_engine import PerceptionBuilder
    from agent.core.perception.perception_trace import PerceptionTrace
    from agent.core.tools.module import Tools
    from agent.types.agent_loop import LoopConfig
    from agent.types.perception.anchor import AnchorConfig
    from agent.types.perception.engine import PerceptionConfig
    from scripts.evaluation_agent import EvaluationTools, FrozenEvaluationMemory

    trace = AgentLoopTrace(EventBus(), PerceptionTrace())
    memory = FrozenEvaluationMemory(storage, snapshot)
    tools = Tools(trace=trace)
    tools.load(EvaluationTools(*(tool for tool in memory.get_tools() if tool.name != "memory_edit"),
                               *([world.tool()] if world else [])))
    tools.prepare()
    perception = PerceptionBuilder(
        trace=trace.perception,
        config=PerceptionConfig(anchor_config=AnchorConfig(enabled=False)),
    )
    return EvaluationAgent(model, evaluation_scope=snapshot.scope, perception=perception, tools=tools, skills=None, store=storage.sessions,
                 memory=memory, trace=trace, config=LoopConfig(max_iterations=8, model_retries=0))


def run_case(
    output,
    name,
    batches,
    question,
    expected,
    extractor_model,
    answer_model,
    embedding,
    judge,
):
    from agent.core.memory.memory_context_loader import MemoryContextLoader
    from agent.core.memory.memory_reflection import MemoryReflection
    from agent.types.memory.experience import MemoryExperienceConfig
    from agent.core.storage.sqlite.markdown_documents import MarkdownDocuments

    output.mkdir(parents=True, exist_ok=True)
    scope = IdentityScope(tenant_id="minimal-memory-smoke", user_id=name)
    storage = RuntimeStorage.open(output / "runtime.db")
    storage.memory_jobs.activate_model(experience_model_key(answer_model))
    extractor = MemoryExtractor(extractor_model, storage.memory)
    vector = MemoryEmbeddingWorker(storage, embedding=embedding)
    worker = MemoryReviewWorker(
        storage,
        MemoryBatchReviewer(extractor),
        storage.review_committer,
        maintenance=(vector,),
    )
    phases, number = [], 1
    for batch in batches:
        commit_sources(storage, scope, batch, start=number)
        number += len(batch)
        processed = worker.process_pending()
        phases.append(
            {
                "processed_jobs": processed,
                "cards": [
                    c.model_dump(mode="json") for c in storage.memory.search(scope)
                ],
            }
        )
    storage.review_scheduler.flush_all()
    worker.process_pending()
    jobs = storage.memory_jobs.list(job_type="extract")
    if not jobs or any(j.status != "completed" for j in jobs):
        raise RuntimeError(
            "提取任务失败或尚未完成：" + str([(j.status, j.last_error) for j in jobs])
        )
    cards = storage.memory.search(scope)
    if not cards:
        raise RuntimeError("真实提取没有卡片，保留失败记录")
    embedding_status = vector.run_once(scope)
    cached = [
        c for c in storage.memory.search(scope) if c.kind.value == "reusable_experience"
    ]
    cache_reused = (
        all(cached_embedding(c, embedding.model) is not None for c in cached)
        and not embedding_status.embedded
        and not embedding_status.errors
    )
    retriever = MemoryRetriever(storage.db, memory_jobs=storage.memory_jobs)
    session = storage.sessions.get_or_create("answer", scope=scope)
    manuals = MarkdownDocuments(output / "manuals", storage.db)
    loader = MemoryContextLoader(
        output / "manuals", documents=manuals, experience_retriever=retriever
    )
    snapshot = loader.freeze(scope, session_id=session.session_id, query=question)
    world = SandboxTests() if name == "bounded-experience" else None
    from scripts.evaluation_agent import run_evaluation_turn
    agent = make_agent(answer_model, storage, snapshot, world)
    try:
        answer = run_evaluation_turn(agent, session, scope, question,
            ephemeral_prompt="本轮只使用memory_search/read读取当前卡片，不读取来源历史。需要执行时仅用隔离测试工具，操作后verify验收。回答保留项目范围和单次观察限制。")
    finally:
        agent.tools.stop()
    trace = agent.trace.perception.get(answer.turn_id)
    session = storage.sessions.get_session(answer.session_id)
    clock = time.time() + 181
    reflect = MemoryReflection(
        storage, judge, MemoryExperienceConfig(), clock=lambda: clock
    )
    while reflect.run_once():
        pass
    reflection_jobs = storage.memory_jobs.list(job_type="reflection")
    before = [storage.memory.get(c.card_id).model_dump(mode="json") for c in cards]
    assert not reflect.run_once()
    after = [storage.memory.get(c.card_id).model_dump(mode="json") for c in cards]
    checks = {fragment: fragment in (answer.final_text or "") for fragment in expected}
    tools = [t.model_dump(mode="json") for t in session.tool_calls]
    if world:
        checks["真实验收"] = world.interpreter == "project_venv" and any(
            e["arguments"]["operation"] == "verify" for e in world.events
        )
        checks["reflection落库"] = bool(reflection_jobs) and all(
            j.status == "completed" for j in reflection_jobs
        )
    else:
        checks["主动搜索"] = any(
            t.tool_name == "memory_search" and t.ok for t in session.tool_calls
        )
        checks["更正已生效"] = "周三18" not in (answer.final_text or "")
    result = dict(
        case=name,
        passed=answer.completed
        and all(checks.values())
        and before == after
        and cache_reused,
        source_origin="固定测评素材，业务结果来自隔离状态机",
        phases=phases,
        question=question,
        answer=answer.final_text,
        completed=answer.completed,
        error=answer.error,
        answer_checks=checks,
        production_recall_ids=[c.card_id for c in snapshot.experience_entries],
        actual_snapshot=snapshot.model_dump(mode="json"),
        requests_trace=trace.model_dump(mode="json") if trace else None,
        tools=tools,
        events=world.events if world else [],
        embedding_cache_reused=cache_reused,
        feedback_replay_idempotent=before == after,
        jobs=[asdict(j) for j in storage.memory_jobs.list()],
        final_cards=after,
    )
    save(output / "result.json", result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    calls, results, clients = [], [], []
    journal = args.output / "calls.json"
    try:
        embedding_http, judge_http = AuditHttp("embedding", calls, journal), AuditHttp(
            "jev", calls, journal
        )
        clients = [embedding_http, judge_http]
        embedding = ArkEmbedding.from_env(client=embedding_http)
        judge = build_experience_judge()
        if embedding is None or judge is None:
            raise ValueError("向量或JEV服务未配置")
        judge._client = judge_http
        model = DoubaoModel("deepseek-v4-flash")
        for name, batches, question, expected in CASES:
            try:
                results.append(
                    run_case(
                        args.output / name,
                        name,
                        batches,
                        question,
                        expected,
                        AuditModel(model, "extraction", calls, journal),
                        AuditModel(model, "answer", calls, journal),
                        embedding,
                        judge,
                    )
                )
            except Exception as exc:
                failure = dict(
                    case=name,
                    passed=False,
                    error_type=type(exc).__name__,
                    error=str(exc),
                )
                (args.output / name).mkdir(exist_ok=True)
                save(args.output / name / "failure.json", failure)
                results.append(failure)
    finally:
        for client in clients:
            client.client.close()
        save(
            args.output / "summary.json",
            dict(
                passed=len(results) == 2 and all(r["passed"] for r in results),
                cases=results,
                call_count=len(calls),
            ),
        )
    print(
        json.dumps(
            dict(
                passed=len(results) == 2 and all(r["passed"] for r in results),
                cases=[{k: r[k] for k in ("case", "passed")} for r in results],
                calls=len(calls),
            ),
            ensure_ascii=False,
        )
    )
    return 0 if len(results) == 2 and all(r["passed"] for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
