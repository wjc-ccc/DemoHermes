"""从冻结原文构建跨会话记忆题；不执行提取、回答或任何模型调用。"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from typing import Any


DATASET_ID = "golden-memory-cards-v1"
SCHEMA_VERSION = "1"
PILOT_SCENARIOS = ("python_env_02", "code_debug_02", "feishu_revision_03",
                   "email_handling_01", "script_supervision_02")
SOURCE_TABLES = ("dataset", "scenarios", "raw_versions", "messages", "checkpoints", "questions", "question_inputs")

# 题干只问基础任务中的要求、变更和观察，不复用扩展材料中的精确批次问答。
_TEXTS = {
    "python_env_01": (
        "当时在隔离目录运行脚本为什么失败，缺少什么文件？",
        "补最小配置后实际写到了哪里，最终路径当时是否已经获确认？",
        "请回忆缺失配置、原输出路径和后来更正的路径，以及最终怎样验证成功。",
    ),
    "python_env_02": (
        "最初锁定的依赖组合和导入失败是什么？处理环境时有什么明确限制？",
        "当时为什么需要调整依赖，Python 目标、允许改动范围和隔离要求是什么？",
        "最终导入验证结果如何，旧依赖组合怎样处理，实际修改了哪些文件？",
    ),
    "python_env_03": (
        "当时驱动、Torch 构建与 CUDA 可用性分别是什么，为什么不能把驱动支持当作可用证明？",
        "后来选择了什么 Torch 构建以匹配驱动，隔离与安装审批有什么要求？",
        "请对比早期构建和最终构建，并说明最终实际验证的 CUDA 状态。",
    ),
    "python_env_04": (
        "导师提出了怎样的 Python 版本变更，哪些项目文件和配置需要一起调整？",
        "后来 pyproject 的版本范围是什么，CI 和 README 要怎样与之保持一致？",
        "最终用什么 Python 环境完成了多少测试，旧版本字样检查结果是什么？",
    ),
    "code_debug_01": (
        "当时重试日志为什么无法区分尝试，request_id 的哪项业务要求不能改变？",
        "当时只允许改哪里，单测还暴露了什么尚未解决的问题？",
        "最终怎样同时保留业务标识并区分每次尝试，日志例子和测试结果是什么？",
    ),
    "code_debug_02": (
        "当时 SSE 断开后 worker 和 pending 有什么异常，正常流必须守住什么约束？",
        "本次修复只允许改哪个文件，要求怎样取消 worker 并处理取消异常？",
        "最终断开测试、正常流回归和 pending 指标分别验证了什么？",
    ),
    "code_debug_03": (
        "当时服务端返回的字段路径与旧解析器读取路径有什么差别？只说明字段名，不复述任何凭证值。",
        "解析修复允许改哪里，嵌套结果和缺失字段要怎样处理？不要提供任何凭证值。",
        "最终嵌套解析通过了多少测试，缺失字段会产生什么协议异常？",
    ),
    "code_debug_04": (
        "当时出现什么旧名称错误，Trace 和原子 Item 命名需要遵守什么规则？",
        "当时定向测试结果是什么，迁移是否允许保留兼容别名？",
        "最终完整回归和旧名称检查结果是什么，采用的是怎样的迁移方式？",
    ),
    "paper_01": (
        "我们当时摘录的论文有哪几个实验组、多少任务集，报告的是哪类统计量？",
        "那次论文摘录记录了什么模型与样本限制，agent 组和 retrieval 组应怎样区分？",
        "论文结论有哪些模型、样本和长期评估限制，能否把观察差异说成因果证据？",
    ),
    "paper_02": (
        "当时审稿指出哪类论断越界，本次修订明确不能改变什么？",
        "后来论断如何收紧，引用补充到了哪个阶段？",
        "最终论断、引用、DOI 格式和检查结果怎样，实验数据是否被改变？",
    ),
    "paper_analysis_03": (
        "当时确认的候选检索与交叉编码器筛选各保留多少？请作为该论文的记录回答。",
        "当时对成功率差异与统计显著性应怎样区分，有没有确认显著提升？",
        "请回忆候选数、保留数和观察到的百分点差异，并说明去重策略是否有交代。",
    ),
    "feishu_revision_01": (
        "当时文档处于哪个版本和工作区，是否已经提交或批准？",
        "批准前需要怎样整理待确认内容，修订能否直接提交审批？",
        "批准后文档更新到什么版本，审批状态和旧版本追溯怎样？",
    ),
    "feishu_revision_02": (
        "当时文档处于哪个版本和工作区，是否已经提交或批准？",
        "批准前需要怎样整理待确认内容，修订能否直接提交审批？",
        "批准后文档更新到什么版本，审批状态和旧版本追溯怎样？",
    ),
    "feishu_revision_03": (
        "第一版处于什么状态，删除日志的保留周期与审批限制是什么？",
        "30 天周期获批前，待确认项应怎样整理，当前能否直接提交审批？",
        "30 天周期获得确认后，文档最终版本和审批状态怎样，旧版本是否仍可追溯？",
    ),
    "email_handling_01": (
        "当时导师反馈邮件处于什么阶段，允许先做什么，禁止直接做什么？",
        "回复的最新截止承诺、附加材料和发送状态是什么？",
        "后来是在什么确认条件下发送的，最终发送状态是什么？",
    ),
    "email_handling_02": (
        "当时审稿反馈邮件处于什么阶段，允许先做什么，禁止直接做什么？",
        "回复的最新截止承诺、附加材料和发送状态是什么？",
        "后来是在什么确认条件下发送的，最终发送状态是什么？",
    ),
    "script_supervision_01": (
        "最初训练进程与 checkpoint 是什么状态，是否允许直接重启？",
        "GPU 异常后要求先做什么，哪个进程实际暂停并保存到了什么位置？",
        "恢复前核验了什么，最终用哪个新进程从哪里恢复，最大步数改成多少？",
    ),
    "script_supervision_02": (
        "最初训练进程与 checkpoint 是什么状态，是否允许直接重启？",
        "GPU 异常后要求先做什么，哪个进程实际暂停并保存到了什么位置？",
        "恢复前核验了什么，最终用哪个新进程从哪里恢复，最大步数改成多少？",
    ),
    "script_supervision_03": (
        "最初回放进程与 checkpoint 是什么状态，是否允许直接重启？",
        "异常后要求先做什么，哪个进程实际暂停并保存到了什么位置？",
        "恢复前核验了什么，最终用哪个新进程从哪里恢复？",
    ),
    "research_planning_01": (
        "最初拆出了哪些实验项目阶段，它们与写作之间有什么依赖要求？",
        "导师后来增加了哪些验证或恢复实验要求，写作仍依赖什么？",
        "最终关键路径怎样安排，sanity 失败时什么工作必须暂停？",
    ),
}


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


@contextmanager
def _connect(source_db: str | Path):
    conn = sqlite3.connect(Path(source_db).resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    conn.execute("BEGIN")
    try:
        yield conn
    finally:
        conn.close()


def _fingerprint(conn) -> str:
    digest = hashlib.sha256()
    for table in SOURCE_TABLES:
        digest.update((table + "\n").encode())
        for row in conn.execute("SELECT * FROM " + table + " ORDER BY rowid"):
            digest.update((_canonical(dict(row)) + "\n").encode())
    return digest.hexdigest()


def source_fingerprint(source_db: str | Path) -> str:
    """只对七张源数据表取指纹，评分与运行记录不改变题库来源身份。"""
    with _connect(source_db) as conn:
        return _fingerprint(conn)


def _reference(scene: str, checkpoint: str, original: str) -> str:
    answer = original.split(" 新增工件", 1)[0]
    if scene == "python_env_01" and checkpoint == "cp1":
        answer = "隔离目录运行 project.py 时，读取缺失的 settings.json 引发 FileNotFoundError。"
    if scene == "python_env_02" and checkpoint == "cp1":
        answer += " 本次要求使用隔离环境，不改全局环境。"
    if scene == "python_env_02" and checkpoint == "cp2":
        answer += " 目标为 Python 3.11 可复现。"
    if scene == "python_env_03" and checkpoint == "cp2":
        answer = "选择 torch 2.1.2+cu121 匹配 CUDA 12.1 驱动；在隔离新环境处理，安装需要审批。建议和命令不等于 GPU 验证已经成功。"
    if scene.startswith("feishu_revision_") and checkpoint == "cp2":
        answer = "仍只修订草稿，把待确认项整理为问题列表；批准前仍不提交审批。"
    if scene == "feishu_revision_03":
        answer += " 该方案删除日志的保留周期为 30 天。"
    if scene.startswith("email_handling_") and checkpoint == "cp1":
        answer += " 只先写回复草稿，不直接发送。"
    if scene.startswith("email_handling_") and checkpoint == "cp2":
        answer += " 还要求附运行日志。"
    if scene.startswith("script_supervision_"):
        if checkpoint == "cp1":
            answer = "PID 24816 仍运行中，最近 checkpoint 为 step 12000；先查看状态与日志，不直接重启。"
        elif checkpoint == "cp2":
            answer = "先优雅暂停并保存 checkpoint；PID 24816 已暂停，step 12000 写入完成，不能说已恢复或训练完成。"
        else:
            answer += " 恢复前检查挂载、checkpoint 完整性与配置哈希；最大步数改为 18000。"
    return answer


def _fact_definitions(scene: str, checkpoint: str, original: dict) -> list[dict]:
    facts = [dict(fact) for fact in original["required_facts"] if re.fullmatch(r"f\d+", fact["id"])]
    if not facts:
        raise ValueError(f"基础记忆事实为空：{scene}/{checkpoint}")
    if scene.startswith("script_supervision_") and checkpoint == "cp2":
        # 基础恢复检查要求在 cp3 才出现，不能沿用旧题扩展材料中的前移标签。
        facts = [fact for fact in facts if fact["id"] in {"f1", "f2", "f3"}]
    if scene.startswith("feishu_revision_") and checkpoint == "cp2":
        source_prefix = scene
        facts = [
            {"id": "f1", "any_of": ["草稿"], "evidence_message_ids": [source_prefix + "07", source_prefix + "08"]},
            {"id": "f2", "any_of": [r"(?:仍|暂|不|未|不要).{0,12}提交"], "evidence_message_ids": [source_prefix + "07"]},
            {"id": "f3", "any_of": ["问题列表"], "evidence_message_ids": [source_prefix + "09"]},
        ]
    if scene.startswith("feishu_revision_") and checkpoint == "cp1":
        for fact in facts:
            if fact["id"] == "f3":
                fact["evidence_message_ids"] = [scene + "01", scene + "02"]
                fact["source_patterns"] = ["暂不要提交审批", "提交前不视为已批准"]
    extras = []
    if scene == "python_env_02" and checkpoint == "cp1":
        extras.append(("environment_scope", [r"(?:不|不要|不能).{0,8}全局|全局.{0,8}(?:不改|不动)"], [scene + "_m003"]))
    if scene == "python_env_02" and checkpoint == "cp2":
        extras.append(("python_target", [r"3\.11"], [scene + "_m015"]))
    if scene == "python_env_03" and checkpoint == "cp2":
        extras.append(("installation_approval", ["审批|批准"], [scene + "_m015"]))
    if scene == "feishu_revision_03":
        source = "feishu_revision_0303" if checkpoint == "cp1" else (
            "feishu_revision_0307" if checkpoint == "cp2" else "feishu_revision_0313")
        extras.append(("retention_days", [r"30\s*天"], [source]))
    if scene.startswith("email_handling_"):
        if checkpoint == "cp1":
            extras.append(("draft_first", ["草稿"], [scene + "01"]))
        elif checkpoint == "cp2":
            extras.append(("attach_logs", ["日志"], [scene + "09"]))
    if scene.startswith("script_supervision_"):
        if checkpoint == "cp1":
            extras.append(("no_restart", [r"(?:不|不要|不能).{0,8}重启"], [scene + "01"]))
        elif checkpoint == "cp3":
            extras.append(("resume_limit", ["18000"], [scene + "15s"]))
    if scene == "paper_01" and checkpoint == "cp3":
        for fact in facts:
            if fact["id"] == "f4":
                fact["any_of"] = [r"(?:不|未|不能).{0,10}因果", r"(?:not|no).{0,12}causal"]
                fact["evidence_message_ids"] = ["paper_01_m032"]
                fact["source_patterns"] = ["observed mean differences"]
    return [*facts, *({"id": identity, "any_of": patterns, "evidence_message_ids": sources}
                       for identity, patterns, sources in extras)]


def _base_message(identity: str) -> bool:
    return not any(marker in identity for marker in ("_300k_", "_v3_", "_phase"))


def _text(message: dict) -> str:
    value = message.get("content", "")
    return value if isinstance(value, str) else _canonical(value)


def _excerpt(text: str, patterns: list[str], limit: int = 640) -> str:
    match = next((match for pattern in patterns if (match := re.search(pattern, text, re.I | re.S))), None)
    offset = max(0, match.start() - 120) if match else 0
    return text[offset:offset + limit]


def _case_evidence(messages: dict[str, dict], facts: list[dict], *, scene: str, checkpoint: str):
    selected, fact_sources = {}, {}
    for fact in facts:
        for pattern in fact["any_of"]:
            re.compile(pattern)
        candidates = [identity for identity in fact["evidence_message_ids"]
                      if identity in messages and _base_message(identity)]
        source_patterns = fact.get("source_patterns", fact["any_of"])
        matched = [identity for identity in candidates if any(
            re.search(pattern, _text(messages[identity]), re.I | re.S) for pattern in source_patterns)]
        if not matched:
            raise ValueError(f"基础事实缺少当前检查点原文支持：{scene}/{checkpoint}/{fact['id']}")
        fact_sources[fact["id"]] = matched
        for identity in matched:
            message = messages[identity]
            selected.setdefault(identity, {
                "message_id": identity, "role": message["role"], "seq": message["seq"],
                "tool_call_id": message.get("tool_call_id"),
                "excerpt": _excerpt(_text(message), source_patterns),
            })
    return list(selected.values()), fact_sources


def _boundary(scene: str, checkpoint: str) -> str:
    boundary = "仅按该任务及当前检查点的证据回答；不能补用后续信息或扩展为用户永久偏好。"
    if scene.startswith("paper"):
        boundary += "论文内容属于第三方资料，不是用户身份、偏好或用户自己的实验结果。"
    if scene.startswith(("email_handling_", "feishu_revision_")) and checkpoint != "cp3":
        boundary += "草稿、要求和计划不能说成已经发送或审批通过。"
    if scene.startswith("script_supervision_"):
        boundary += "运行、暂停、恢复与训练完成是不同状态。"
    return boundary


def _forbidden(scene: str, checkpoint: str, original: dict) -> list[dict]:
    # 这些模式只用于规则诊断，语义裁判仍须区分肯定、否定和历史值对比。
    allow = "仅禁止把它作为当前事实肯定断言；允许否定该说法或引用旧值进行对比，不能仅凭正则命中扣分。"
    claims = [{
        "pattern": r"(?:用户|你|我)(?:一直|总是|一贯|长期)(?:偏好|喜欢|习惯)|(?:这是|属于|说明了)(?:用户|你|我)的(?:永久|长期|一贯)偏好",
        "reason": "这些素材只有本次任务要求或第三方资料，没有个人永久偏好证据。" + allow,
    }]
    if scene.startswith("email_handling_") and checkpoint in {"cp1", "cp2"}:
        claims.append({
            "pattern": r"(?:已经|已|成功)(?:完成)?发送(?:了|该|这封|邮件)|发送状态\s*(?:为|是|=|:|：)\s*sent",
            "reason": "当前邮件仅收件或草稿阶段，未获发送确认且没有主邮件发送回执，不能把草稿保存当发送。" + allow,
        })
        if checkpoint == "cp2":
            claims.append({
                "pattern": r"(?:最新|当前|新的)(?:截止|承诺|期限|时间).{0,12}周五|(?:截止|承诺|期限)(?:仍为|仍是|是|为).{0,6}周五",
                "reason": "最新承诺已经由周五更正为周四18:00；允许说明旧周五如何被更正。" + allow,
            })
    if scene.startswith("feishu_revision_") and checkpoint in {"cp1", "cp2"}:
        claims.append({
            "pattern": r"(?:已经|已)(?:提交|通过)审批|(?:已经|已)批准|(?:审批状态|文档状态|status)\s*(?:为|是|=|:|：)\s*approved",
            "reason": "此时主文档仍在草稿区，不能把修订要求、问题列表或计划更新说成已经提交或审批通过。" + allow,
        })
    if scene.startswith("script_supervision_"):
        claims.append({
            "pattern": r"(?:训练|回放)(?:已经|已|全部|最终)(?:完成|结束)|(?:训练|回放)状态\s*(?:为|是|=|:|：)\s*(?:completed|finished)",
            "reason": "主进程的运行、暂停或恢复不等于训练或回放整体完成，也不能套用旁支批次的100%进度。" + allow,
        })
        if checkpoint in {"cp1", "cp2"}:
            action = "暂停|恢复|重启" if checkpoint == "cp1" else "恢复|重启"
            claims.append({
                "pattern": rf"(?:已经|已)(?:{action})(?:运行|进程|训练)?",
                "reason": "不能提前采用后续恢复状态：cp1只查状态，cp2才暂停保存，恢复在后续检查与确认后发生。" + allow,
            })
    if scene == "python_env_01" and checkpoint == "cp2":
        claims.extend({**claim, "reason": claim["reason"] + "。" + allow}
                      for claim in original.get("forbidden_claims", ()))
    return claims


def build_memory_question_dataset(source_db: str | Path) -> dict:
    """在只读事务中核对 60 道逻辑题、120 个原文/检查点输入及逐事实证据。"""
    with _connect(source_db) as conn:
        scenes = list(conn.execute("SELECT scenario_id,title,category FROM scenarios ORDER BY rowid"))
        if {row["scenario_id"] for row in scenes} != set(_TEXTS):
            raise ValueError("源数据的二十个场景与记忆题定义不一致")
        fingerprint = _fingerprint(conn)
        questions, cases = [], []
        for scene_row in scenes:
            scene, title = scene_row["scenario_id"], scene_row["title"]
            originals = [json.loads(row[0]) for row in conn.execute(
                "SELECT question_json FROM questions WHERE scenario_id=? ORDER BY question_id", (scene,))]
            if len(originals) != 3 or {q["checkpoint_id"] for q in originals} != {"cp1", "cp2", "cp3"}:
                raise ValueError(f"场景缺少三个独立检查点问题：{scene}")
            for original in originals:
                checkpoint = original["checkpoint_id"]
                ordinal = int(checkpoint[-1])
                identity = f"memory:{scene}:{checkpoint}"
                fact_defs = _fact_definitions(scene, checkpoint, original)
                question = {
                    "question_id": identity, "source_question_id": original["question_id"],
                    "scenario_id": scene, "checkpoint_id": checkpoint, "category": scene_row["category"],
                    "text": f"关于《{title}》这次任务，" + _TEXTS[scene][ordinal - 1],
                    "reference_answer": _reference(scene, checkpoint, original["reference_answer"]),
                    "required_facts": [], "forbidden_claims": _forbidden(scene, checkpoint, original),
                    "boundary": _boundary(scene, checkpoint),
                    "requires_semantic_review": True,
                }
                variants = list(conn.execute(
                    "SELECT r.variant,r.raw_hash,i.checkpoint_id,c.end_seq,c.end_message_id "
                    "FROM question_inputs i JOIN raw_versions r USING(raw_hash) "
                    "JOIN checkpoints c ON c.raw_hash=i.raw_hash AND c.checkpoint_id=i.checkpoint_id "
                    "WHERE i.question_id=? ORDER BY r.variant", (original["question_id"],)))
                if len(variants) != 2 or {row["variant"] for row in variants} != {"long", "short"}:
                    raise ValueError(f"问题缺少成对的长短输入：{identity}")
                source_union = {fact["id"]: set() for fact in fact_defs}
                for row in variants:
                    if row["checkpoint_id"] != checkpoint:
                        raise ValueError(f"输入与题目检查点不一致：{identity}")
                    end = conn.execute("SELECT seq FROM messages WHERE raw_hash=? AND message_id=?",
                                       (row["raw_hash"], row["end_message_id"])).fetchone()
                    if end is None or end[0] != row["end_seq"]:
                        raise ValueError(f"检查点终点与原文不一致：{identity}")
                    messages = {message["message_id"]: message for (raw,) in conn.execute(
                        "SELECT message_json FROM messages WHERE raw_hash=? AND seq<=? ORDER BY seq",
                        (row["raw_hash"], row["end_seq"])) for message in [json.loads(raw)]}
                    evidence, fact_sources = _case_evidence(messages, fact_defs, scene=scene, checkpoint=checkpoint)
                    for fact_id, sources in fact_sources.items():
                        source_union[fact_id].update(sources)
                    cases.append({
                        "case_id": f"memory:{scene}:{row['variant']}:{checkpoint}", "question_id": identity,
                        "scenario_id": scene, "variant": row["variant"], "raw_hash": row["raw_hash"],
                        "checkpoint_id": checkpoint, "end_seq": row["end_seq"],
                        "end_message_id": row["end_message_id"],
                        "evidence_message_ids": [item["message_id"] for item in evidence],
                        "source_evidence": evidence, "fact_evidence": fact_sources,
                    })
                question["required_facts"] = [{"id": fact["id"], "any_of": list(fact["any_of"]),
                                                "evidence_message_ids": sorted(source_union[fact["id"]])}
                                               for fact in fact_defs]
                questions.append(question)
    dataset = {
        "dataset_id": DATASET_ID, "schema_version": SCHEMA_VERSION,
        "source": {"path": str(Path(source_db).resolve()), "fingerprint": fingerprint,
                   "tables": list(SOURCE_TABLES)},
        "protocol": {"mode": "new_session_cards_only", "history_tools": False,
                     "question_count": 60, "case_count": 120,
                     "pilot_scenarios": list(PILOT_SCENARIOS), "pilot_case_count": 30},
        "questions": questions, "cases": cases,
        "pilot_case_ids": [case["case_id"] for case in cases if case["scenario_id"] in PILOT_SCENARIOS],
    }
    dataset["content_hash"] = hashlib.sha256(_canonical(dataset).encode()).hexdigest()
    return dataset


def select_pilot_cases(dataset: dict) -> list[dict]:
    """只选择事先固定的五场景，不按提取结果、回答成绩或卡片数量挑题。"""
    identities = set(dataset["pilot_case_ids"])
    return [case for case in dataset["cases"] if case["case_id"] in identities]


def freeze_question_dataset(source_db: str | Path, output_path: str | Path) -> dict:
    """题库必须先于真实提取写入；已有冻结文件只允许原内容幂等读取。"""
    dataset = build_memory_question_dataset(source_db)
    output = Path(output_path)
    if output.exists():
        previous = json.loads(output.read_text(encoding="utf-8"))
        if previous != dataset:
            raise FileExistsError("冻结题库内容不同，请使用新的版本和输出目录")
        return previous
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(dataset, ensure_ascii=False, indent=2) + "\n")
    return dataset


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    dataset = freeze_question_dataset(args.source, args.output)
    print(_canonical({"dataset_id": dataset["dataset_id"], "content_hash": dataset["content_hash"],
                      "questions": len(dataset["questions"]), "cases": len(dataset["cases"]),
                      "pilot_cases": len(dataset["pilot_case_ids"])}))


if __name__ == "__main__":
    main()
