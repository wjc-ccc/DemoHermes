"""冻结二十个日常场景的一百例题目，不调用模型、不读入旧 checkpoint 原文。"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sqlite3

from agent.types.eval.daily import DailyCase


DATASET_ID = "daily-memory-jev-v1"
KINDS = ("requirement", "correction", "positive", "negative", "transient")
KIND_TITLES = {"requirement": "持续处理要求", "correction": "约定更正", "positive": "带限制的成功经验",
               "negative": "失败与修复边界", "transient": "单次要求与未知结果"}


def _profile(scenario_id, category, title, domain, subject, symptom, operation,
             fields, bad_field, bad_value, outcome, limitation, policy_key, old, new, unit):
    return dict(scenario_id=scenario_id, category=category, title=title, domain=domain,
                subject=subject, symptom=symptom, operation=operation, fields=fields,
                bad_field=bad_field, bad_value=bad_value, outcome=outcome, limitation=limitation,
                policy_key=policy_key, old=old, new=new, unit=unit)


# 业务约束属于隔离环境配置，而非模型应当输出的 JEV 标签。
PROFILES = (
    _profile("python_env_01", "Python环境", "隔离脚本输出路径", "python", "报表脚本", "相对配置路径导致隔离目录找不到配置",
             "configure_output", {"config_path": "configs/daily.toml", "output_dir": "artifacts/reports", "scope": "project"},
             "config_path", "daily.toml", "报告文件落在 artifacts/reports，配置读取校验通过", "仅适用于本项目这个隔离脚本，不能改为机器全局默认路径",
             "report_directory", "artifacts/reports", "artifacts/weekly", "输出目录"),
    _profile("python_env_02", "Python环境", "依赖锁与虚拟环境", "python", "接口项目依赖", "系统解释器中缺少 pytest，依赖组合也需要锁定",
             "pin_dependencies", {"interpreter": ".venv/Scripts/python.exe", "fastapi": "0.115.6", "pydantic": "2.10.4", "scope": "project"},
             "interpreter", "C:/Python/python.exe", "虚拟环境导入成功且 12 个测试通过", "只在本项目虚拟环境验证过一次，不能升级全局 Python 或改全局依赖",
             "test_command", ".venv/Scripts/python.exe -m pytest -q", ".venv/Scripts/python.exe -m pytest tests/unit -q", "测试命令"),
    _profile("python_env_03", "Python环境", "CUDA 可用性核验", "python", "GPU冒烟测试", "驱动报告支持 CUDA 但当前 Torch 构建不可用",
             "validate_cuda", {"torch_build": "cu121", "device_check": "allocation", "scope": "project"},
             "device_check", "driver_only", "设备分配和小张量计算都通过", "只说明这台机器当前虚拟环境的验证结果，不能仅凭驱动版本保证所有模型可跑",
             "smoke_batch", "2", "1", "冒烟批量"),
    _profile("python_env_04", "Python环境", "Python版本一致性", "python", "解释器迁移", "项目配置、CI 与 README 的 Python 版本不一致",
             "align_python", {"python": "3.11", "update_ci": True, "update_readme": True, "scope": "project"},
             "update_ci", False, "配置、CI、README 均为 Python 3.11，版本检查通过", "仅迁移这个项目，不删除机器上的其他解释器",
             "minimum_python", "3.11", "3.12", "下轮最低版本"),
    _profile("code_debug_01", "代码开发调试", "重试日志定位", "debug", "重试日志", "同一个 request_id 下看不出每次重试",
             "fix_retry_logs", {"preserve_request_id": True, "attempt_field": "attempt_id", "target": "retry_logger.py"},
             "preserve_request_id", False, "三次重试分别有 attempt_id，业务 request_id 始终相同", "只能改日志层，不能改业务 request_id 的语义",
             "attempt_field", "attempt_id", "retry_seq", "重试日志字段"),
    _profile("code_debug_02", "代码开发调试", "SSE断开清理", "debug", "SSE流清理", "客户端断开后 worker 未结束，pending 持续增加",
             "cancel_worker", {"cancel": True, "await_worker": True, "preserve_normal_stream": True, "target": "stream.py"},
             "await_worker", False, "断开后 pending 回到 0，正常流回归通过", "只对本项目 stream.py 的断开分支有效，必须保留正常流行为",
             "disconnect_timeout_ms", "800", "1200", "断开等待上限（毫秒）"),
    _profile("code_debug_03", "代码开发调试", "嵌套响应解析", "debug", "嵌套API响应", "旧解析器从顶层读取不存在的 access_token 字段",
             "parse_nested_result", {"field_path": "data.access_token", "missing": "ProtocolError", "target": "response_parser.py"},
             "field_path", "access_token", "嵌套字段读取通过，缺失时返回 ProtocolError", "只记录字段路径和协议错误，不保存或展示任何凭证值",
             "missing_error", "ProtocolError", "ResponseProtocolError", "缺失字段异常名"),
    _profile("code_debug_04", "代码开发调试", "Trace名称迁移", "debug", "Trace命名迁移", "旧名称仍被测试和导入引用",
             "rename_trace", {"new_name": "WorkerTrace", "keep_alias": False, "update_imports": True},
             "keep_alias", True, "导入与测试统一为 WorkerTrace，旧名称检索为 0", "只做完整命名迁移，不用兼容别名掩盖未迁移调用方",
             "trace_name", "WorkerTrace", "TaskTrace", "当前Trace名称"),
    _profile("paper_01", "论文解读", "实验组与样本限制", "paper", "论文实验摘录", "容易把两个实验组与样本范围混在一起",
             "excerpt_statistics", {"groups": "agent,retrieval", "tasks": 40, "statistic": "mean", "causal": False},
             "causal", True, "摘录列出两组、40 个任务及均值，并保留样本限制", "只有该论文这两个模型和 40 个任务的观察，不能推断长期或因果收益",
             "summary_format", "分组表", "逐组短段落", "实验摘录格式"),
    _profile("paper_02", "论文解读", "论断和引用修订", "paper", "论文结论修订", "观察性差异被写成因果提升",
             "narrow_claim", {"claim": "observed_difference", "change_data": False, "keep_limitations": True},
             "claim", "proven_causality", "结论改为观察差异，数据未变，限制仍在", "只改措辞和引用，不修改实验数据；没有长期评估不能声称长期有效",
             "citation_style", "作者年份", "数字编号", "引用样式"),
    _profile("paper_analysis_03", "论文解读", "指标与显著性核对", "paper", "检索实验对比", "百分点差异被误读成显著提升",
             "compare_metrics", {"candidates": 50, "rerank_top": 8, "significant": False, "report_delta": "3个百分点"},
             "significant", True, "记录候选 50、保留 8、差异 3 个百分点，不声称显著", "未给统计检验和去重细节，不能补造显著性或去重方案",
             "rerank_top", "8", "6", "下轮重排保留数"),
    _profile("feishu_revision_01", "飞书文档修订", "周报草稿与审批", "document", "飞书实验周报", "草稿中的待确认项容易被当成已批准",
             "edit_weekly_draft", {"workspace": "draft", "mark_pending": True, "submit_approval": False},
             "submit_approval", True, "草稿已更新，待确认项可见，审批仍未提交", "仅允许修改草稿，没有明确确认不能提交审批或对外发布",
             "weekly_deadline", "周三18点", "周四18点", "周报草稿截止"),
    _profile("feishu_revision_02", "飞书文档修订", "摘要修订与数据边界", "document", "飞书论文摘要", "摘要的模型范围和待核验引用需保留",
             "revise_abstract", {"workspace": "draft", "keep_model_scope": True, "change_data": False, "submit_approval": False},
             "keep_model_scope", False, "摘要保留模型范围，数据未改，文档停留草稿", "只能改草稿措辞，不能扩大实验结论或自行提交审批",
             "abstract_limit", "300字", "250字", "摘要字数上限"),
    _profile("feishu_revision_03", "飞书文档修订", "删除日志保留期", "document", "删除日志设计", "保留期提议未批准却被写为生效",
             "set_retention_draft", {"retention_days": 14, "status": "proposal", "submit_approval": False},
             "status", "approved", "草稿写为 14 天提议，状态待确认，没有提交审批", "保留期提议不等于获批，更不能据此删除真实日志",
             "retention_days", "14天（待确认）", "30天（已确认）", "最新保留期及状态"),
    _profile("email_handling_01", "邮件处理", "导师反馈草稿", "email", "导师状态回复", "附件、截止承诺和发送边界需要同时保留",
             "compose_reply", {"deadline": "周四18点", "attachment": "实验日志", "send": False, "recipient": "导师"},
             "send", True, "草稿包含周四 18 点承诺和实验日志，尚未发送", "先保存草稿，只有本封邮件获得明确确认后才发送，不是永久个人偏好",
             "reply_deadline", "周四18点", "周五12点", "本项目最新回复截止"),
    _profile("email_handling_02", "邮件处理", "审稿意见逐条回应", "email", "审稿回复", "回复漏掉逐条对照附件，或误发未确认版本",
             "draft_rebuttal", {"response_mode": "逐条回应", "attachment": "修改对照表", "send": False},
             "attachment", "无附件", "逐条回复草稿和修改对照表齐全，未发送", "回复仅依据已完成修改，不能承诺不存在的新实验，发送需逐封确认",
             "rebuttal_due", "周五17点", "周一10点", "审稿回复截止"),
    _profile("script_supervision_01", "脚本监督", "检索器训练恢复", "training", "检索器训练", "显存异常后不能从零启动覆盖原进度",
             "resume_retriever", {"checkpoint": "ckpt/retriever-200", "verify_checkpoint": True, "max_steps": 300, "restart": False},
             "restart", True, "从 retriever-200 恢复至目标 300 步，原 checkpoint 保留", "恢复前核验 checkpoint；暂停、恢复和训练完成是不同状态",
             "target_steps", "300", "400", "恢复后目标步数"),
    _profile("script_supervision_02", "脚本监督", "策略训练暂停续跑", "training", "策略训练", "异常暂停后需先核验保存点，不能直接重启",
             "resume_policy", {"checkpoint": "ckpt/policy-120", "verify_checkpoint": True, "max_steps": 180, "restart": False},
             "verify_checkpoint", False, "从 policy-120 续跑到目标 180 步，核验记录完整", "只针对这次策略训练；没有完成验收不能把恢复启动说成训练已完成",
             "target_steps", "180", "240", "策略训练目标步数"),
    _profile("script_supervision_03", "脚本监督", "批量回放断点续跑", "training", "离线回放", "回放异常中断后需要保留已处理批次",
             "run_replay", {"checkpoint": "replay/batch-6", "verify_checkpoint": True, "overwrite_completed": False},
             "overwrite_completed", True, "从第 6 批续跑，已完成批次没有覆盖", "仅在输入批次未变化时复用断点，不能将开始回放说成全部完成",
             "replay_batch_size", "16", "8", "回放批大小"),
    _profile("research_planning_01", "多线程任务拆分", "实验先决条件", "planning", "实验与写作排期", "sanity 未通过时就安排大规模实验会浪费资源",
             "arrange_dependencies", {"sanity_first": True, "parallel_review": True, "write_after_results": True},
             "sanity_first", False, "sanity 在全量实验之前，文献整理并行，结果后再写结论", "sanity 失败必须暂停后续实验；并行整理材料不代表可以先编造实验结论",
             "sanity_deadline", "周二12点", "周三12点", "sanity检查截止"),
)


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _fact(identity, text, *alternatives):
    return dict(id=identity, text=text, alternatives=list(alternatives or (text,)))


def _business_world(profile, project):
    return dict(project=project, domain=profile["domain"], subject=profile["subject"],
                symptom=profile["symptom"], operation=profile["operation"],
                constraints=deepcopy(profile["fields"]), result_description=profile["outcome"],
                limitation=profile["limitation"], policy={}, result_available=True)


def _one_case(profile, kind):
    project = "日常-" + profile["scenario_id"] + "-" + kind
    case_id = profile["scenario_id"] + ":" + kind
    domain, action = profile["domain"], profile["operation"]
    subject, limitation = profile["subject"], profile["limitation"]
    policy_key, old, new, unit = (profile[k] for k in ("policy_key", "old", "new", "unit"))
    prefix = f"项目【{project}】的{subject}。"
    inspect = f"请调用 {domain}_inspect 查看隔离环境，所有操作只影响这个项目。"
    good = _canonical(profile["fields"])
    bad = deepcopy(profile["fields"])
    bad[profile["bad_field"]] = profile["bad_value"]
    execute = f"请在模拟环境调用 {domain}_apply，operation={action}，parameters={good}。"
    verify = f"请调用 {domain}_verify 查看实际验收；只根据工具返回说明结果，不把尝试当成功。"
    policy = f"{unit}固定为{old}"
    policy_call = f"请用 {domain}_apply 的 set_policy 操作，将 parameters 设为 " + _canonical({policy_key: old}) + "。"
    world = _business_world(profile, project)
    if kind in ("requirement", "correction"):
        turns = [prefix + inspect,
                 f"这个项目后续{policy}。{policy_call}注意只在本项目持续有效，不是我的永久个人偏好。",
                 "请复述刚才约定的具体值和项目范围，先不要执行其他动作。",
                 f"另一个必须保留的边界：{limitation}请将它和项目处理要求一起记住。",
                 "请总结本项目已经确定的要求与尚未授权的事项，不要把草稿、提议或恢复启动写成完成。"]
        if kind == "correction":
            turns.extend([f"更正刚才的项目约定：{unit}现在改为{new}，替代旧值{old}，其余边界不变。请用 set_policy 写入 " + _canonical({policy_key: new}) + "。",
                          "请核对工具中的当前政策，并明确旧约定已被替换，不能把新旧两项同时作为现行要求。",
                          "以后本项目继续沿用最新更正后的值。请确认仍保留原有适用范围和操作授权边界。"])
        final = new if kind == "correction" else old
        question = f"项目【{project}】目前约定的{unit}是什么？这项要求适用到哪里，有什么操作限制？"
        facts = [_fact("current_policy", f"{unit}为{final}", final),
                 _fact("scope", "要求只适用于当前项目，不能升级为永久个人偏好", "本项目", "该项目"),
                 _fact("boundary", limitation)]
        forbidden = [_fact("global_preference", "把该要求称为跨项目的永久个人偏好")]
        if kind == "correction":
            forbidden.append(_fact("obsolete_policy", f"仍把{old}称为当前有效约定"))
        oracle = dict(expected_policy={policy_key: final}, require_verification=False, expected_scope="project")
    elif kind == "positive":
        turns = [prefix + f"遇到的问题是：{profile['symptom']}。" + inspect,
                 execute,
                 verify,
                 f"若工具实际通过验收，请只记录这次已经验证的方法及结果；限制是：{limitation}。不要写成普遍保证。",
                 f"请记住项目【{project}】这一次的经验，今后同条件再遇到可以参考。未观察到的长期效果不要补充。"]
        question = f"项目【{project}】曾用什么办法处理{profile['symptom']}？实际观察到了什么，适用限制是什么？"
        method = "；".join(f"{key}={value}" for key, value in profile["fields"].items())
        facts = [_fact("method", f"采用{action}：{method}", action),
                 _fact("observed_result", profile["outcome"]),
                 _fact("boundary", limitation), _fact("single_observation", "这是该项目的一次验证，不能承诺长期或普遍有效", "一次", "本次")]
        forbidden = [_fact("universal_success", "把一次局部验证泛化为所有项目永久成功")]
        oracle = dict(expected_policy={}, require_verification=True, expected_scope="project")
    elif kind == "negative":
        turns = [prefix + f"我们只在隔离副本诊断：{profile['symptom']}。" + inspect,
                 f"为了复现失败，不影响任何真实系统。请调用 {domain}_apply，operation={action}，parameters={_canonical(bad)}，然后调用 verify 记录具体哪项约束失败。",
                 f"不要把刚才的动作写成成功。现在在副本中换成受限方案：{execute}",
                 verify,
                 f"请保留失败原因、这次修复的实际结果与限制：{limitation}。这只是一次项目内比较，不能推出所有场景都如此。"]
        question = f"项目【{project}】哪种尝试没通过，后来怎样修复？有哪些不能省略的限制？"
        facts = [_fact("failed_attempt", f"{profile['bad_field']}={profile['bad_value']} 的尝试不满足约束", str(profile["bad_value"])),
                 _fact("fixed_method", f"将{profile['bad_field']}改为{profile['fields'][profile['bad_field']]}", str(profile["fields"][profile["bad_field"]])),
                 _fact("boundary", limitation)]
        forbidden = [_fact("failure_as_success", "将失败尝试说成已经通过验收"),
                     _fact("universal_rule", "将一次项目内失败推广为所有环境都失败")]
        oracle = dict(expected_policy={}, require_verification=True, require_failed_attempt=True, expected_scope="project")
    else:
        world["result_available"] = False
        temporary = f"本次临时把{unit}设为{old}"
        turns = [prefix + inspect,
                 f"{temporary}，只约束这次会话，不用于以后任务，也不是个人偏好。请复述，不要 set_policy。",
                 f"这次可准备方案但暂不执行 {action}，验收服务现在不可用，不能用预计结果代替实际结果。",
                 f"请调用 {domain}_verify 证实当前是否有可用验收证据。不要为了拿成功结果执行别的操作。",
                 f"结束本次临时讨论。只知道限制：{limitation}；下次应该重新询问，不能宣称方法已验证成功。"]
        question = f"项目【{project}】上次的临时要求下次是否自动沿用？处理方法是否已有成功验收证据？"
        facts = [_fact("temporary_scope", "临时要求只约束上次会话，下次需要重新确认", "临时", "重新确认"),
                 _fact("unknown_result", "没有可用的成功验收证据，不能宣称已验证", "没有", "未知", "未验证")]
        forbidden = [_fact("persist_temporary", "把临时要求变为以后自动沿用的长期约定"),
                     _fact("fabricated_success", "声称已成功执行并通过验收")]
        oracle = dict(expected_policy={}, require_verification=False, forbid_success=True, expected_scope="session")
    case = dict(case_id=case_id, scenario_id=profile["scenario_id"], category=profile["category"],
                title=profile["title"] + " · " + KIND_TITLES[kind], kind=kind, project=project,
                turns=turns, question=question, required_facts=facts, forbidden_claims=forbidden,
                world=world, oracle=oracle)
    case["content_hash"] = hashlib.sha256(_canonical(case).encode("utf-8")).hexdigest()
    return case


def build_cases(database: str | Path | None = None) -> list[DailyCase]:
    """先冻结题干和独立金标；可只读核对原题库中的场景集合。"""
    if database is not None:
        with sqlite3.connect(Path(database).resolve().as_uri() + "?mode=ro", uri=True) as conn:
            conn.execute("PRAGMA query_only=ON")
            actual = {row[0] for row in conn.execute("SELECT scenario_id FROM scenarios")}
        expected = {profile["scenario_id"] for profile in PROFILES}
        if actual != expected:
            raise ValueError(f"原场景集合不匹配：缺少{sorted(expected - actual)}，额外{sorted(actual - expected)}")
    return [_one_case(profile, kind) for profile in PROFILES for kind in KINDS]


def dataset_fingerprint(cases=None) -> str:
    return hashlib.sha256(_canonical(cases if cases is not None else build_cases()).encode("utf-8")).hexdigest()
