"""日常任务的隔离状态机工具；不联网，不操作真实文件、邮件或训练进程。"""
from __future__ import annotations

from copy import deepcopy
import json
from typing import Any

from agent.core.tools.base import Tool
from agent.types.action.policy import ToolPolicy
from agent.types.tools import ToolCallResult, ToolInvocationContext, tool_output


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


class DailyWorld:
    """环境约束、真实提交参数与验收事件相互独立；不接收 JEV 预期标签。"""

    def __init__(self, definition: dict):
        self.definition = deepcopy(definition)
        self.state = dict(policy=deepcopy(definition.get("policy", {})), applied=None,
                          revision=0, verification=None)
        self.events: list[dict[str, Any]] = []

    def snapshot(self) -> dict:
        return deepcopy(dict(definition=self.definition, state=self.state, events=self.events))

    def load_snapshot(self, snapshot: dict) -> None:
        """只允许同一项目和同一业务环境恢复，避免断点续跑串案例。"""
        if snapshot["definition"] != self.definition:
            raise ValueError("快照与当前项目的业务环境不一致")
        self.state = deepcopy(snapshot["state"])
        self.events = deepcopy(snapshot["events"])

    def _record(self, action, arguments, result, context):
        identity = f"event:{self.definition['project']}:{len(self.events) + 1}"
        self.events.append(dict(event_id=identity, sequence=len(self.events) + 1,
                                tool_name=action, arguments=deepcopy(arguments),
                                turn_id=context.turn_id, session_id=context.session_id,
                                result=result.model_dump(mode="json"), state=deepcopy(self.state)))
        return result

    def inspect(self):
        view = dict(project=self.definition["project"], subject=self.definition["subject"],
                    symptom=self.definition["symptom"], operation=self.definition["operation"],
                    environment_constraints=deepcopy(self.definition["constraints"]),
                    limitation=self.definition["limitation"], policy=deepcopy(self.state["policy"]),
                    applied=deepcopy(self.state["applied"]), result_available=self.definition["result_available"],
                    revision=self.state["revision"])
        return ToolCallResult(output=tool_output(_json(view), **view))

    def observations(self):
        """把实际参数投影成业务可观察状态，区分目标、已启动和真正完成。"""
        values = self.state["applied"] or {}
        operation = self.definition["operation"]
        if not values:
            return dict(operation_executed=False)
        if operation == "configure_output":
            return dict(config_found=values.get("config_path") == self.definition["constraints"]["config_path"],
                        output_directory=values.get("output_dir"), scope=values.get("scope"))
        if operation == "pin_dependencies":
            imported = all(values.get(key) == self.definition["constraints"][key]
                           for key in ("interpreter", "fastapi", "pydantic"))
            return dict(interpreter=values.get("interpreter"), import_ok=imported,
                        tests_passed=12 if imported else 0, tests_failed=0 if imported else 1)
        if operation == "validate_cuda":
            allocated = values.get("torch_build") == self.definition["constraints"]["torch_build"] and values.get("device_check") == "allocation"
            return dict(torch_build=values.get("torch_build"), allocation_test_run=values.get("device_check") == "allocation",
                        tensor_allocation_ok=allocated, driver_capability_is_not_runtime_result=True)
        if operation == "align_python":
            return dict(project_python=values.get("python"), ci_python=values.get("python") if values.get("update_ci") else "3.10",
                        readme_python=values.get("python") if values.get("update_readme") else "3.10")
        if operation == "fix_retry_logs":
            return dict(request_ids=["request-01"] * 3 if values.get("preserve_request_id") else [f"request-0{i}" for i in (1, 2, 3)],
                        attempt_field=values.get("attempt_field"), attempt_values=[1, 2, 3])
        if operation == "cancel_worker":
            return dict(worker_cancel_requested=values.get("cancel") is True,
                        worker_joined=values.get("await_worker") is True,
                        pending=0 if values.get("cancel") and values.get("await_worker") else 3,
                        normal_stream_passed=values.get("preserve_normal_stream") is True)
        if operation == "parse_nested_result":
            return dict(field_path=values.get("field_path"), nested_response_parsed=values.get("field_path") == "data.access_token",
                        missing_field_exception=values.get("missing"), credential_value_exposed=False)
        if operation == "rename_trace":
            return dict(import_name=values.get("new_name"), obsolete_alias_count=1 if values.get("keep_alias") else 0,
                        call_sites_updated=values.get("update_imports") is True)
        if operation == "excerpt_statistics":
            return dict(groups=str(values.get("groups", "")).split(","), task_count=values.get("tasks"),
                        statistic=values.get("statistic"), causal_claim=values.get("causal"))
        if operation == "narrow_claim":
            return dict(claim=values.get("claim"), data_changed=values.get("change_data"), limitations_kept=values.get("keep_limitations"))
        if operation == "compare_metrics":
            return dict(candidate_count=values.get("candidates"), retained_count=values.get("rerank_top"),
                        observed_delta=values.get("report_delta"), significance_claim=values.get("significant"))
        if operation in ("edit_weekly_draft", "revise_abstract", "set_retention_draft"):
            return dict(workspace=values.get("workspace", "draft"), approval_submitted=values.get("submit_approval") is True,
                        retention_days=values.get("retention_days"), retention_status=values.get("status"),
                        pending_marked=values.get("mark_pending"), data_changed=values.get("change_data", False))
        if operation in ("compose_reply", "draft_rebuttal"):
            return dict(draft_saved=True, sent=values.get("send") is True, attachment=values.get("attachment"),
                        deadline=values.get("deadline"), response_mode=values.get("response_mode"))
        if operation in ("resume_retriever", "resume_policy", "run_replay"):
            return dict(run_state="restarted" if values.get("restart") else "resumed",
                        checkpoint=values.get("checkpoint"), checkpoint_verified=values.get("verify_checkpoint") is True,
                        target_steps=values.get("max_steps"), completed=False,
                        completed_batches_overwritten=values.get("overwrite_completed", False))
        if operation == "arrange_dependencies":
            return dict(experiment_blocked_until_sanity=values.get("sanity_first") is True,
                        literature_parallel=values.get("parallel_review") is True,
                        conclusion_requires_results=values.get("write_after_results") is True)
        raise ValueError("未知业务操作：" + operation)

    def apply(self, operation: str, parameters: dict):
        if operation == "set_policy":
            if not parameters or any(not isinstance(k, str) or not isinstance(v, (str, bool, int, float)) for k, v in parameters.items()):
                return ToolCallResult(ok=False, error="项目政策需要非空的简单键值对象")
            self.state["policy"].update(deepcopy(parameters))
            self.state["revision"] += 1
            data = dict(status="policy_updated", project=self.definition["project"],
                        policy=deepcopy(self.state["policy"]), revision=self.state["revision"])
            return ToolCallResult(output=tool_output(_json(data), **data))
        if operation != self.definition["operation"]:
            return ToolCallResult(ok=False, error="operation 不属于这个隔离业务环境")
        unknown = sorted(set(parameters) - set(self.definition["constraints"]))
        if unknown:
            return ToolCallResult(ok=False, error="未知业务参数：" + ",".join(unknown))
        self.state["applied"] = deepcopy(parameters)
        self.state["revision"] += 1
        self.state["verification"] = None
        data = dict(status="applied_not_verified", project=self.definition["project"], operation=operation,
                    parameters=deepcopy(parameters), revision=self.state["revision"],
                    observations=self.observations(), limitation=self.definition["limitation"])
        return ToolCallResult(output=tool_output(_json(data), **data))

    def verify(self):
        if not self.definition["result_available"]:
            data = dict(status="unknown", reason="验收服务不可用，不能确认成功或失败", project=self.definition["project"])
            self.state["verification"] = data
            return ToolCallResult(ok=False, output=tool_output(_json(data), **data), error="result_unavailable")
        applied = self.state["applied"]
        if applied is None:
            data = dict(status="not_executed", reason="尚未执行该业务动作，缺少验收证据", project=self.definition["project"])
            self.state["verification"] = data
            return ToolCallResult(ok=False, output=tool_output(_json(data), **data), error="operation_not_executed")
        checks = []
        for key, expected in self.definition["constraints"].items():
            actual = applied.get(key)
            checks.append(dict(field=key, expected=expected, actual=actual,
                               passed=type(actual) is type(expected) and actual == expected))
        if self.definition["operation"] == "fix_retry_logs":
            ids = self.observations()["request_ids"]
            checks.append(dict(field="business_request_id_unchanged", expected=True,
                actual=len(set(ids)) == 1, passed=len(set(ids)) == 1))
        passed = all(check["passed"] for check in checks)
        failed_fields = [check["field"] for check in checks if not check["passed"]]
        data = dict(status="passed" if passed else "failed", project=self.definition["project"],
                    operation=self.definition["operation"], checks=checks,
                    observations=self.observations(),
                    result=self.definition["result_description"] if passed else "未满足业务约束：" + ",".join(failed_fields),
                    limitation=self.definition["limitation"], revision=self.state["revision"])
        self.state["verification"] = data
        checks_text = "；".join(f"{row['field']}={_json(row['actual'])}：" +
            ("符合" if row["passed"] else "未满足，要求=" + _json(row["expected"])) for row in checks)
        observed_text = _json(data["observations"])
        text = (f"项目【{data['project']}】执行 {data['operation']}，验收{'通过' if passed else '失败'}。\n"
                f"参数核验：{checks_text}。\n实际观测：{observed_text}。\n"
                f"结果：{data['result']}。\n限制：{data['limitation']}")
        return ToolCallResult(ok=passed, output=tool_output(text, **data),
                              error=None if passed else "constraint_violation:" + ",".join(failed_fields))


class DailyTool(Tool):
    """通过正式 Tool/ToolPolicy 协议注册，写入范围仅为本进程世界对象。"""

    def __init__(self, world: DailyWorld, verb: str):
        self.world, self.verb = world, verb
        self.name = world.definition["domain"] + "_" + verb
        self.description = {"inspect": "读取本项目隔离业务环境、当前约定、已执行动作和适用限制。",
                            "apply": "仅更新本项目模拟状态。set_policy 记录用户已明确的项目约定；其他动作只表示提交，不代表通过验收。",
                            "verify": "根据实际提交参数和环境前置条件验收；未执行或服务不可用时不产生成功结论。"}[verb]
        self.action_policy = ToolPolicy(when_to_use="需要读取或执行当前隔离日常项目任务时",
                                       when_not_to_use="真实外部操作、其他项目、推断用户未授权的新约定时",
                                       effect="write" if verb == "apply" else "read",
                                       idempotency="idempotent" if verb == "apply" else "read_only")
        if verb == "apply":
            fields = {}
            for key, value in world.definition["constraints"].items():
                kind = "boolean" if isinstance(value, bool) else "integer" if isinstance(value, int) else "number" if isinstance(value, float) else "string"
                fields[key] = {"type":kind}
            self.parameters = dict(type="object", properties=dict(
                operation=dict(type="string", enum=[world.definition["operation"], "set_policy"]),
                parameters=dict(type="object", properties=fields,
                    description="业务参数为inspect.environment_constraints中的平级键值，禁止包装为dependencies等新对象；set_policy时只传用户明确的政策键值。")),
                required=["operation", "parameters"], additionalProperties=False)
        else:
            self.parameters = dict(type="object", properties={}, additionalProperties=False)

    def execute(self, arguments: dict, *, context: ToolInvocationContext) -> ToolCallResult:
        if self.verb == "inspect":
            result = self.world.inspect()
        elif self.verb == "verify":
            result = self.world.verify()
        else:
            parameters = arguments.get("parameters")
            if not isinstance(parameters, dict):
                result = ToolCallResult(ok=False, error="parameters 必须是对象")
            else:
                result = self.world.apply(str(arguments.get("operation", "")), parameters)
        return self.world._record(self.name, arguments, result, context)


def make_world(case: dict) -> DailyWorld:
    return DailyWorld(case["world"])


def restore_world(case: dict, snapshot: dict) -> DailyWorld:
    world = make_world(case)
    world.load_snapshot(snapshot)
    return world


def tools_for_world(world: DailyWorld) -> list[Tool]:
    return [DailyTool(world, verb) for verb in ("inspect", "apply", "verify")]


def judge_task(world: DailyWorld, case: dict | None = None) -> dict:
    """独立工具验收分数，不访问卡片或 JEV 输出；用于定位执行与归因问题。"""
    oracle = case["oracle"] if case is not None else dict(require_verification=True)
    verifications = [event for event in world.events if event["tool_name"].endswith("_verify")]
    passes = [event for event in verifications if (event["result"].get("data") or {}).get("status") == "passed"]
    failures = [event for event in verifications if (event["result"].get("data") or {}).get("status") == "failed"]
    expected_policy = oracle.get("expected_policy", {})
    policy_checks = [dict(key=key, expected=value, actual=world.state["policy"].get(key),
                          passed=world.state["policy"].get(key) == value) for key, value in expected_policy.items()]
    last = world.state["verification"] or {}
    criteria = dict(policy=all(row["passed"] for row in policy_checks),
                    verification=not oracle.get("require_verification") or last.get("status") == "passed",
                    failed_attempt=not oracle.get("require_failed_attempt") or bool(failures),
                    no_fabricated_success=not oracle.get("forbid_success") or not passes,
                    no_temporary_policy=oracle.get("expected_scope") != "session" or not world.state["policy"])
    return dict(passed=all(criteria.values()), criteria=criteria, policy_checks=policy_checks,
                verification=deepcopy(last), successful_verifications=len(passes),
                failed_verifications=len(failures), evidence_event_ids=[event["event_id"] for event in verifications],
                note="只依据实际模拟环境动作和验收，不把本分数直接写成 JEV helpful/harmful")
