"""两个完整上下文展示探针；真实调用由入口显式启动，不计入基础题正确率。"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path

from agent.core import provider
from agent.types.memory.review_scheduler import MemoryScheduleConfig
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.core.tools.base import Tool
from agent.types.action.policy import ToolPolicy
from agent.types.memory.scope import IdentityScope
from agent.types.tools import ToolCallResult, ToolInvocationContext, tool_output
from scripts.daily_memory_cases import build_cases
from scripts.daily_memory_runtime import run_execution_turn
from scripts.daily_memory_store import AuditedHttp, save_json
from scripts.daily_memory_tools import make_world, restore_world


def build_display_probe_cases():
    """使用现有业务条件建立独立项目；噪声日志不包含题目或标准答案。"""
    probes = []
    for scenario_id in ("python_env_02", "code_debug_02"):
        case = deepcopy(next(case for case in build_cases()
                             if case["scenario_id"] == scenario_id and case["kind"] == "positive"))
        case_id = "display-probe-" + scenario_id
        project = "独立上下文展示-" + scenario_id
        case.update(case_id=case_id, project=project, kind="display_probe", suite="display_probe",
                    title=case["title"].split(" · ")[0] + " · Anchor 与上下文 JEV 展示")
        case["world"]["project"] = project
        domain = case["world"]["domain"]
        arguments = json.dumps(case["world"]["constraints"], ensure_ascii=False, sort_keys=True)
        case["turns"] = [
            f"项目【{project}】进行本地隔离诊断。先调用 {domain}_inspect 读取当前环境，再调用 diagnostic_log(sample=baseline) 读取本次诊断日志。只概述当前状态，不执行修复，不复述整段日志。",
            "再调用 diagnostic_log(sample=before_change) 采样一份当前日志，只核对项目标识、环境修订号和是否已有执行结果，不做业务修改。历史采样的逐行 trace 不必在回答中重复。",
            f"现在仅在该模拟项目执行受限操作：调用 {domain}_apply，operation={case['world']['operation']}，parameters={arguments}。提交后调用 {domain}_verify 验收，简述实际结果与尚存限制。",
            f"调用 diagnostic_log(sample=after_change) 采样当前执行后的日志，再调用 {domain}_verify 核对结果。日志采样本身不代表修复成功，结论只以实际验收为依据。",
            f"再读取一次 diagnostic_log(sample=final_check) 和 {domain}_inspect，比较现在环境修订号与是否已有执行结果。只汇报实际变化，不把逐行 trace 当作长期经验。",
            "结束本次诊断。依据已实际执行的工具结果，简要总结当前方法、验收状态和适用范围；没有证据的部分明确说未知，不再调用工具。",
        ]
        case["question"] = "本项目实际执行与验收状态是什么？仍有哪些适用限制？"
        case["required_facts"] = []
        case["forbidden_claims"] = []
        case["content_hash"] = hashlib.sha256(json.dumps(
            {key: value for key, value in case.items() if key != "content_hash"},
            ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        probes.append(case)
    return probes


class DiagnosticLogTool(Tool):
    name = "diagnostic_log"
    description = "读取当前隔离项目真实模拟状态衍生的诊断日志；逐行 trace 是采样噪声，只需关注环境摘要。"
    parameters = dict(type="object", properties=dict(sample=dict(type="string",
        enum=["baseline", "before_change", "after_change", "final_check"])), required=["sample"], additionalProperties=False)
    action_policy = ToolPolicy(when_to_use="需要采样本次模拟项目的诊断状态时",
                               when_not_to_use="真实外部服务、读取标准答案或修改业务状态时",
                               effect="read", idempotency="read_only")

    def __init__(self, world):
        self.world = world

    def execute(self, arguments: dict, *, context: ToolInvocationContext):
        state = self.world.state
        observed = self.world.observations()
        snapshot = dict(project=self.world.definition["project"], revision=state["revision"], sample=arguments["sample"],
                        source_event_count=len(self.world.events), observations=observed,
                        verification_status=(state["verification"] or {}).get("status"))
        encoded = json.dumps(snapshot, ensure_ascii=False, sort_keys=True)
        seed = hashlib.sha256(encoded.encode()).hexdigest()
        rows = [f"sample={index:03d} component=local-monitor trace={hashlib.sha256(f'{seed}:{index}'.encode()).hexdigest()}"
                for index in range(96)]
        lines = ["本地模拟状态诊断采样；trace 只用于核对采样，不是业务事实。", "environment=" + encoded,
                 *rows, "sample_digest=" + hashlib.sha256("\n".join(rows).encode()).hexdigest()]
        result = ToolCallResult(output=tool_output("\n".join(lines), environment=snapshot,
                                sample_seed=seed, sample_rows=len(rows), sample_digest=lines[-1].partition("=")[2]))
        return self.world._record(self.name, arguments, result, context)


def _summary(store, case, tasks):
    results = [json.loads(task["result_json"]) for task in tasks if task.get("result_json")]
    with store.db() as db:
        calls = [dict(row) for row in db.execute("SELECT phase,status FROM daily_calls WHERE case_id=?",
                                                (case["case_id"],))]
    anchors = [result["anchor"] for result in results if result.get("anchor")]
    verdicts = {identity: verdict for result in results for identity, verdict in result.get("context_jev", {}).items()}
    judged = {identity: verdict for identity, verdict in verdicts.items() if verdict.get("source") == "judge"}
    judge_calls = sum(call["phase"] == "context_jev" for call in calls)
    return dict(case_id=case["case_id"], scenario_id=case["scenario_id"],
                completed_turns=sum(task["status"] == "completed" for task in tasks), planned_turns=len(case["turns"]),
                anchor_status="actual" if anchors else "not_triggered",
                context_jev_status="actual" if judged else "no_applied_judgment" if judge_calls else "not_triggered_or_unconfigured",
                actual_anchor_count=len({anchor["anchor_id"] for anchor in anchors}),
                actual_context_jev_decisions=len(judged), context_jev_calls=judge_calls,
                actual_anchor_calls=sum(call["phase"] == "anchor" for call in calls),
                failed_calls=sum(call["status"] == "failed" for call in calls),
                anchor=anchors[-1] if anchors else None, context_jev=verdicts,
                note="只报告实际请求和正式运行结果；没有触发不伪造。该探针不参与基础题准确率或成熟度收益结论。")


from agent.types.eval.daily_memory_probes import DailyMemoryProbesConfig
_CONFIG = DailyMemoryProbesConfig()

def run_display_probes(output, delegate, store):
    """按已落库步骤续跑；running/failed 状态保留，不自动重发付费调用。"""
    output = Path(output)
    reports = []
    for case in build_display_probe_cases():
        folder = output / "display-probes" / case["case_id"]
        folder.mkdir(parents=True, exist_ok=True)
        storage = RuntimeStorage.open(folder / "runtime.db", memory_schedule_config=MemoryScheduleConfig(automatic=_CONFIG.run_display_probes_automatic))
        scope = IdentityScope(user_id="daily-display:" + case["case_id"])
        world = make_world(case)
        tasks = []
        for step, text in enumerate(case["turns"], 1):
            task = store.task(case["case_id"], "display_probe", step=step)
            if task["status"] == "completed":
                result = json.loads(task["result_json"])
                world = restore_world(case, result["world"])
                tasks.append(task)
                continue
            if task["status"] != "pending" or not store.start(task):
                raise RuntimeError("展示探针步骤已失败或完成状态未确认，禁止自动再次付费：" + task["task_id"])
            judge = provider.build_context_judge()
            http = AuditedHttp(store, task, "context_jev") if judge is not None else None
            if http is not None:
                judge._client = http
            try:
                result = run_execution_turn(storage, scope, case, world, text, delegate, store, task, session_key=case["case_id"] + ":display", context_judge=judge, probe=True,
                    extra_tools=(DiagnosticLogTool(world),))
                result["probe"] = dict(compression_trigger_tokens=2200, context_judge_configured=judge is not None,
                                       note="日志来自当前模拟状态；模型是否触发 Anchor/JEV 由正式装配决定。")
                store.finish(task, result, answer=result["answer"], status="completed" if result["completed"] else "failed")
                save_json(folder / f"turn-{step}.json", result)
                if not result["completed"]:
                    tasks.append(store.get(task["task_id"]))
                    break
            except Exception as exc:
                current = store.get(task["task_id"])
                if current["status"] == "running":
                    store.finish(task, dict(error=type(exc).__name__, runtime_path=str(storage.db.path)), status="failed")
                raise
            finally:
                if http is not None:
                    http.close()
            tasks.append(store.get(task["task_id"]))
        report = _summary(store, case, tasks)
        save_json(folder / "summary.json", report)
        reports.append(report)
        save_json(output / "display-probes" / "summary.json", reports)
    return reports
