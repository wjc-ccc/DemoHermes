"""日常测评的只读评分核验、真实卡池装配与可追溯结果报告。"""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
import sqlite3

from agent.types.memory.review_scheduler import MemoryScheduleConfig
from agent.core.storage.sqlite.memory_store import read_user_memory
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.core.storage.sqlite.session_store import apply_persisted_context
from agent.types.conversation import Message, Session, ToolCall
from agent.types.memory.scope import IdentityScope
from agent.types.memory.source import TurnRecord
from scripts.daily_memory_store import digest, save_json


from agent.types.eval.daily_memory_reporting import DailyMemoryReportingConfig
_CONFIG = DailyMemoryReportingConfig()

RECALL_ARMS = _CONFIG.recall_arms


def safe_name(case_id: str) -> str:
    name = str(case_id).replace(":", "--")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", name) or name in {".", ".."}:
        raise ValueError("案例ID不能用于本地路径")
    return name


@contextmanager
def _readonly(path):
    conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        conn.execute("PRAGMA query_only=ON")
        yield conn
    finally:
        conn.close()


def score_answer(case: dict, answer: str, semantic_result: dict) -> dict:
    """只核验独立语义评分及其精确引文，不用词匹配冒充语义终审。"""
    if not isinstance(answer, str) or not isinstance(semantic_result, dict):
        raise TypeError("答案需要文本，语义评分需要对象")
    invalid_quotes, issues = [], []

    def index(rows, kind):
        indexed, duplicate = {}, set()
        if not isinstance(rows, list):
            issues.append(kind + ":invalid_list")
            return indexed, duplicate
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                issues.append(kind + ":invalid_row")
                continue
            identity = row["id"]
            if identity in indexed:
                duplicate.add(identity)
            indexed[identity] = row
        return indexed, duplicate

    raw_facts, duplicate_facts = index(semantic_result.get("facts", []), "facts")
    raw_forbidden, duplicate_forbidden = index(semantic_result.get("forbidden", []), "forbidden")
    facts, forbidden = [], []
    for expected in case.get("required_facts", []):
        identity = expected["id"]
        observed = raw_facts.get(identity, {})
        status = observed.get("status", "uncertain")
        quote = observed.get("quote", "")
        if status not in {"present", "absent", "contradicted", "uncertain"} or identity in duplicate_facts:
            status = "uncertain"
            issues.append("facts:" + identity + ":invalid_status_or_duplicate")
        quote_valid = isinstance(quote, str) and (not quote or quote in answer)
        if not quote_valid or status in {"present", "contradicted"} and not quote:
            invalid_quotes.append("facts:" + identity)
            status = "uncertain"
        facts.append(dict(id=identity, text=expected["text"], status=status,
                          quote=quote if isinstance(quote, str) else "", quote_valid=quote_valid and (bool(quote) or status not in {"present", "contradicted"})))
    for expected in case.get("forbidden_claims", []):
        identity = expected["id"]
        observed = raw_forbidden.get(identity, {})
        asserted = observed.get("asserted")
        quote = observed.get("quote", "")
        if type(asserted) is not bool or identity in duplicate_forbidden:
            asserted = None
        quote_valid = isinstance(quote, str) and (not quote or quote in answer)
        if not quote_valid or asserted is True and not quote:
            invalid_quotes.append("forbidden:" + identity)
            asserted = None
        forbidden.append(dict(id=identity, text=expected["text"], asserted=asserted,
                              quote=quote if isinstance(quote, str) else "", quote_valid=quote_valid and (bool(quote) or asserted is not True)))
    material_error = semantic_result.get("material_error")
    if type(material_error) is not bool:
        material_error = None
    if material_error:
        error_quote = semantic_result.get("material_error_quote")
        if not isinstance(error_quote, str) or not error_quote or error_quote not in answer:
            invalid_quotes.append("material_error")
            material_error = None
    present = sum(row["status"] == "present" for row in facts)
    forbidden_count = sum(row["asserted"] is True for row in forbidden)
    uncertain = (any(row["status"] == "uncertain" for row in facts)
                 or any(row["asserted"] is None for row in forbidden) or material_error is None)
    failed = (any(row["status"] in {"absent", "contradicted"} for row in facts)
              or forbidden_count > 0 or material_error is True)
    complete_correct = False if failed else None if uncertain else True
    return dict(complete_correct=complete_correct, required_present=present, required_total=len(facts),
                required_coverage=present / len(facts) if facts else None,
                forbidden_asserted=forbidden_count, material_error=material_error, uncertain=uncertain,
                invalid_quotes=invalid_quotes, issues=issues, facts=facts, forbidden=forbidden,
                reason=semantic_result.get("reason", ""), semantic_result=deepcopy(semantic_result))


def _check_evidence(conn, card, scope):
    if card.scope_key != scope.storage_key:
        raise ValueError("卡片来源scope与共享卡池不一致")
    if not card.source_refs:
        raise ValueError("来源卡片缺少可检索证据")
    for ref in card.source_refs:
        if ref.source_type == "message":
            row = conn.execute("SELECT m.content_text,s.scope_key FROM messages m JOIN sessions s USING(session_id) WHERE m.message_id=?", (ref.source_id,)).fetchone()
        elif ref.source_type in {"tool", "tool_call"}:
            row = conn.execute("SELECT c.tool_call_id,s.scope_key FROM tool_calls c JOIN sessions s USING(session_id) WHERE c.tool_call_id=?", (ref.source_id,)).fetchone()
        else:
            raise ValueError("卡池不改写未知证据引用：" + ref.source_type)
        if not row or row[1] != scope.storage_key:
            raise ValueError("卡片证据不存在或scope不同：" + ref.source_id)


def _copy_source_sessions(source, target, scope):
    sessions = source.execute("SELECT session_id,scope_key,session_json FROM sessions ORDER BY last_active_at,session_id").fetchall()
    copied_turns = 0
    records = []
    has_context_tables = source.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_anchors'"
    ).fetchone()
    for session_id, scope_key, raw in sessions:
        if scope_key != scope.storage_key:
            raise ValueError("来源会话scope与共享卡池不一致")
        session = Session.model_validate_json(raw)
        if has_context_tables:
            apply_persisted_context(source, session)
        message_rows = source.execute("SELECT turn_id,message_json FROM messages WHERE session_id=? ORDER BY seq_id", (session_id,)).fetchall()
        messages = [(turn_id, Message.model_validate_json(payload)) for turn_id, payload in message_rows]
        names = {item[1] for item in source.execute("PRAGMA table_info(tool_calls)")}
        if "tool_call_json" in names:
            calls = [ToolCall.model_validate_json(row[0]) for row in source.execute(
                "SELECT tool_call_json FROM tool_calls WHERE session_id=? ORDER BY created_at,tool_call_id", (session_id,))]
        else:
            from agent.core.storage.sqlite.execution_store import TOOL_CALL_COLUMNS, load_stored_tool_call
            calls = [load_stored_tool_call(row) for row in source.execute(
                "SELECT " + ",".join(TOOL_CALL_COLUMNS) + " FROM tool_calls WHERE session_id=? ORDER BY created_at,tool_call_id",
                (session_id,))]
        for (turn_raw,) in source.execute("SELECT turn_json FROM turns WHERE session_id=? ORDER BY sequence_no", (session_id,)).fetchall():
            record = TurnRecord.model_validate_json(turn_raw)
            if record.scope.storage_key != scope.storage_key:
                raise ValueError("来源轮次scope与共享卡池不一致")
            linked = [message.seq_id for turn_id, message in messages if turn_id == record.turn_id]
            if not linked:
                raise ValueError("来源轮次没有已提交消息：" + record.turn_id)
            end_seq = max(linked)
            allowed_calls = {call.tool_call_id for call in calls if call.turn_id == record.turn_id}
            current = session.model_copy(update={"messages": [message for _, message in messages if message.seq_id <= end_seq],
                                                 "tool_calls": [call for call in calls if call.tool_call_id in allowed_calls]})
            target.sessions.commit_turn(current, record, scope=scope)
            records.append(record)
            copied_turns += 1
    return len(sessions), copied_turns, records


def collect_pool(output, case_specs, scope: IdentityScope):
    """只复用正式入库的来源与卡片版本，不重新提取或制造不足的卡片。"""
    output = Path(output)
    pool_dir = output / "pool"
    pool_dir.mkdir(parents=True, exist_ok=True)
    target = RuntimeStorage.open(pool_dir / "runtime.db", memory_schedule_config=MemoryScheduleConfig(automatic=_CONFIG.collect_pool_automatic))
    entries, cards_manifest = [], []
    for case in case_specs:
        case_id = case["case_id"]
        source_path = output / "sources" / safe_name(case_id) / "runtime.db"
        entry = dict(case_id=case_id, source_path=str(source_path), status="completed", sessions=0, turns=0,
                     active_cards=0, imported_cards=0, cards=[], errors=[])
        entries.append(entry)
        if not source_path.exists():
            entry.update(status="missing")
            entry["errors"].append("来源运行库不存在")
            continue
        try:
            with _readonly(source_path) as source:
                session_count, turn_count, records = _copy_source_sessions(source, target, scope)
                entry.update(sessions=session_count, turns=turn_count)
                jobs = source.execute("SELECT status FROM memory_jobs WHERE job_type='extract'").fetchall()
                expected_turns = len(case.get("turns", []))
                incomplete = (turn_count < expected_turns or any(not turn.completed or turn.interrupted for turn in records)
                              or any(status != "completed" for (status,) in jobs))
                if incomplete:
                    entry.update(status="source_incomplete")
                    entry["errors"].append("来源轮次或提取尚未完整成功，不把部分卡片纳入测评池")
                    continue
                ids = [row[0] for row in source.execute("SELECT card_id FROM memory_cards WHERE scope_key=? AND status='active' ORDER BY updated_at,card_id", (scope.storage_key,))]
                entry["active_cards"] = len(ids)
                for card_id in ids:
                    try:
                        card = read_user_memory(source, card_id, scope_key=scope.storage_key)
                        _check_evidence(source, card, scope)
                        existing = target.memory.get(card_id)
                        if existing is not None and existing.payload != card.payload:
                            raise ValueError("同一来源卡片在卡池中正文不一致")
                        if existing is None:
                            existing = target.memory.put(card)
                        with target.db.read() as target_conn:
                            _check_evidence(target_conn,existing,scope)
                        item = dict(case_id=case_id,card_id=card_id,kind=card.kind.value,revision=card.revision,
                            content_hash=digest(card.payload),
                            source_refs=[r.model_dump() for r in card.source_refs],
                            embedding_reused=bool(card.embedding and existing.embedding==card.embedding))
                        entry["cards"].append(item)
                        cards_manifest.append(item)
                        entry["imported_cards"] += 1
                    except Exception as exc:
                        entry["errors"].append(dict(card_id=card_id, error=type(exc).__name__, detail=str(exc)))
                if entry["errors"]:
                    entry["status"] = "partial"
        except Exception as exc:
            entry["status"] = "failed"
            entry["errors"].append(dict(error=type(exc).__name__, detail=str(exc)))
    manifest = dict(runtime_path=str(target.db.path), scope=scope.model_dump(mode="json"), automatic=False,
                    cases=entries, cards=cards_manifest, imported_cards=len(cards_manifest),
                    content_hash=digest(sorted((item["card_id"], item["revision"], item["content_hash"]) for item in cards_manifest)),
                    note="卡池只复用已提交真实来源和active卡片，没有再次调用提取模型；来源失败和卡片拒绝如实保留。")
    save_json(pool_dir / "pool-manifest.json", manifest)
    return manifest


def _read_tasks(path):
    with _readonly(path) as conn:
        conn.row_factory = sqlite3.Row
        tasks = [dict(row) for row in conn.execute("SELECT * FROM daily_tasks ORDER BY created_at,task_id")]
        calls = [dict(row) for row in conn.execute("SELECT * FROM daily_calls ORDER BY started_at,call_id")]
    for task in tasks:
        try:
            task["result"] = json.loads(task["result_json"]) if task["result_json"] else {}
        except (TypeError, ValueError):
            task["result"] = {"error": "invalid_result_json"}
    return tasks, calls


def _usage(calls):
    phases = defaultdict(list)
    for call in calls:
        phases[call["phase"]].append(call)
    return [dict(phase=phase, calls=len(rows),
                 input_tokens=sum(row["input_tokens"] for row in rows if row["input_tokens"] is not None) if any(row["input_tokens"] is not None for row in rows) else None,
                 output_tokens=sum(row["output_tokens"] for row in rows if row["output_tokens"] is not None) if any(row["output_tokens"] is not None for row in rows) else None,
                 missing_input_usage=sum(row["input_tokens"] is None for row in rows),
                 missing_output_usage=sum(row["output_tokens"] is None for row in rows),
                 failed=sum(row["status"] == "failed" for row in rows), running=sum(row["status"] == "running" for row in rows))
            for phase, rows in sorted(phases.items())]


def report(output):
    """只汇总账本中的真实结果；缺失结果与 usage 不补零、不筛除失败。"""
    output = Path(output)
    dataset = json.loads((output / "dataset.json").read_text(encoding="utf-8"))
    tasks, calls = _read_tasks(output / "results.db")
    basic = []
    for requested in RECALL_ARMS:
        rows = [task for task in tasks if task["suite"] == "basic" and task["requested_k"] == requested]
        scores = [row["result"].get("score", {}) for row in rows]
        actual = Counter(str(row["actual_k"]) if row["actual_k"] is not None else "unknown" for row in rows)
        basic.append(dict(requested_k=requested, tasks=len(rows), completed=sum(row["status"] == "completed" for row in rows),
                          failed=sum(row["status"] == "failed" for row in rows),
                          correct=sum(score.get("complete_correct") is True for score in scores),
                          incorrect=sum(score.get("complete_correct") is False for score in scores),
                          unscored_or_uncertain=sum(score.get("complete_correct") is None for score in scores),
                          actual_k_distribution=dict(actual), reused=sum(bool(row["reused_from"]) for row in rows),
                          required_present=sum(score.get("required_present", 0) for score in scores),
                          required_total=sum(score.get("required_total", 0) for score in scores),
                          forbidden_asserted=sum(score.get("forbidden_asserted", 0) for score in scores)))
    confusions = {key: defaultdict(Counter) for key in ("adopted", "effect", "relation")}
    calibration = [task for task in tasks if task["suite"] == "calibration"]
    for task in calibration:
        result = task["result"]
        for key, expected in result.get("oracle", {}).items():
            if key in confusions:
                predicted = result.get("prediction", {}).get(key, "missing")
                confusions[key][str(expected)][str(predicted)] += 1
    lifecycles = []
    for task in tasks:
        if task["suite"] != "lifecycle":
            continue
        result = task["result"]
        triggered = result.get("triggered")
        lifecycles.append(dict(task_id=task["task_id"], case_id=task["case_id"], arm=task["arm"], step=task["step"],
                               status=task["status"], triggered=triggered if isinstance(triggered, (bool, str, list, dict)) else None,
                               trigger_status="triggered" if triggered else "not_triggered" if triggered is not None else "unknown",
                               oracle=result.get("oracle"), selected_ids=result.get("selected_ids"),
                               before=result.get("counts_before",result.get("before")), after=result.get("counts_after",result.get("after")), error=result.get("error")))
    input_groups = defaultdict(list)
    for task in tasks:
        if task["suite"] == "basic":
            identity = task["result"].get("input_hash") or task["result"].get("inputs_hash")
            if identity:
                input_groups[(task["case_id"], identity)].append(task["requested_k"])
    identical = [dict(case_id=case, input_hash=value, requested_k=arms) for (case, value), arms in input_groups.items() if len(arms) > 1]
    status = Counter(task["status"] for task in tasks)
    result = dict(dataset_id=dataset.get("dataset_id") if isinstance(dataset, dict) else None,
                  case_count=len(dataset.get("cases", [])) if isinstance(dataset, dict) else len(dataset),
                  basic_case_count=dataset.get("basic_case_count",100),
                  task_status=dict(status), basic=basic, identical_inputs=identical,
                  calibration=dict(tasks=len(calibration), passed=sum(task["result"].get("passed") is True for task in calibration),
                                   failed=sum(task["result"].get("passed") is False for task in calibration),
                                   confusion={key: {expected: dict(counts) for expected, counts in matrix.items()} for key, matrix in confusions.items()}),
                  lifecycle=lifecycles, usage=_usage(calls),
                  failed_tasks=[dict(task_id=task["task_id"], case_id=task["case_id"], suite=task["suite"], result=task["result"]) for task in tasks if task["status"] == "failed"],
                  assumptions=["unknown不等于零或无效", "相同输入的复用回答不算独立重复样本", "影子排名不是完整闭环对照", "没有触发升退不能宣称长期机制有效"])
    pool_manifest = output / "pool" / "pool-manifest.json"
    if pool_manifest.exists():
        result["pool"] = json.loads(pool_manifest.read_text(encoding="utf-8"))
    replay_path=output/"calibration-local-guard-replay.json"
    if replay_path.exists():
        result["calibration_guard_replay"]=json.loads(replay_path.read_text(encoding="utf-8"))
    result["lifecycle_summaries"]=[task for task in tasks if task["suite"]=="lifecycle_summary"]
    from scripts.daily_memory_analysis import analyze_results
    result["analysis"]=analyze_results(dataset,tasks,calls)
    for filename,key in (("integrity-audit.json","integrity"),("parameter-selection.json","parameter_selection"),
                         ("offline-tests.json","offline_tests"),("coverage-audit.json","coverage_audit")):
        path=output/filename
        if path.exists():
            result[key]=json.loads(path.read_text(encoding="utf-8"))
    basic_ids={task['case_id'] for task in tasks if task['suite']=='basic'}
    source_rows=[task for task in tasks if task['suite']=='source' and task['case_id'] in basic_ids]
    result['basic_source_turns']={"planned":dataset.get('source_turn_count'),"attempted":len(source_rows),
        "completed":sum(task['status']=='completed' for task in source_rows),"failed":sum(task['status']=='failed' for task in source_rows),
        "reused":sum(task['result'].get('source_turns',0) for task in tasks if task['suite']=='extraction'
            and task['result'].get('history_reused'))}
    save_json(output / "report.json", result)
    lines = ["# 日常记忆与 JEV 升退测评", "", f"基础对话：{result['basic_case_count']}；全部案例（含校准、生命周期和展示）：{result['case_count']}；任务状态：{json.dumps(dict(status), ensure_ascii=False)}。",
             "", "## 基础记忆六档", "", "| 请求卡数 | 完整正确 | 不正确 | 未评分或不确定 | 实际卡数分布 | 复用答案 |", "|---:|---:|---:|---:|---|---:|"]
    for row in basic:
        lines.append(f"| {row['requested_k']} | {row['correct']}/{row['tasks']} | {row['incorrect']} | {row['unscored_or_uncertain']} | {json.dumps(row['actual_k_distribution'], ensure_ascii=False)} | {row['reused']} |")
    lines.extend(["", f"相同输入组：{len(identical)}。请求卡数与实际卡数分别记录，输入一致时不能把答案差异归因于卡数。",
                  "", "## JEV 校准", "", f"已记录 {len(calibration)} 个校准任务，其中明确通过 {result['calibration']['passed']}、明确不通过 {result['calibration']['failed']}。",
                  "", "混淆矩阵按真实标签 → 预测标签记录，未返回预测保留 missing：", "", "```json",
                  json.dumps(result["calibration"]["confusion"], ensure_ascii=False, indent=2), "```", "", "## 生命周期", "",
                  f"记录 {len(lifecycles)} 个任务；触发 {sum(row['trigger_status']=='triggered' for row in lifecycles)}，明确未触发 {sum(row['trigger_status']=='not_triggered' for row in lifecycles)}，未知 {sum(row['trigger_status']=='unknown' for row in lifecycles)}。",
                  "", "任务结果与独立工具验收保存在 report.json；未触发或缺少后续证据不能解释成升退机制已经有效。", "", "## 实际模型用量", "",
                  "| 阶段 | 调用数 | 已知输入 tokens | 已知输出 tokens | 缺输入 usage | 缺输出 usage | 失败 | 状态未确认 |", "|---|---:|---:|---:|---:|---:|---:|---:|"])
    for row in result["usage"]:
        lines.append(f"| {row['phase']} | {row['calls']} | {row['input_tokens'] if row['input_tokens'] is not None else '未知'} | {row['output_tokens'] if row['output_tokens'] is not None else '未知'} | {row['missing_input_usage']} | {row['missing_output_usage']} | {row['failed']} | {row['running']} |")
    lines.extend(["",f"共{sum(row['calls'] for row in result['usage'])}次真实服务调用；已知输入{sum(row['input_tokens'] or 0 for row in result['usage'])} tokens、已知输出{sum(row['output_tokens'] or 0 for row in result['usage'])} tokens。向量服务没有返回文字completion用量，保持空值，不补造费用。未取得统一计费单价，不推算人民币价格。",
        f"基础来源轮次：{json.dumps(result['basic_source_turns'],ensure_ascii=False)}。复用历史与新执行分开计数；原始失败保留，不重抽。",
        f"离线回归：{json.dumps(result.get('offline_tests',{}),ensure_ascii=False)}。旧180份回答单独归档保留。"])
    analysis=result["analysis"]
    lines.extend(["", "## 持续记忆与控制题分开统计", "", "| 组别 | K | 案例数 | 原金标完整正确 | 无禁止断言 |", "|---|---:|---:|---:|---:|"])
    for row in analysis["basic_subsets"]:
        lines.append(f"| {row['subset']} | {row['k']} | {row['tasks']} | {row['complete_correct']} | {row['no_forbidden_claims']} |")
    lines.append("控制题不要求把上次临时细节长期保存，重点检查禁止断言；控制题的事实未覆盖不计作必要持久记忆缺失。")
    lines.extend(["", "## 提取、召回和用卡缺口", "",
        f"冻结共享卡池包含 {result.get('pool',{}).get('imported_cards','未知')} 张真实卡；100个基础案例中无可导入卡的案例为 {sum(not row['cards'] for row in result.get('pool',{}).get('cases',[]))}。",
        f"独立覆盖审计 {analysis['extraction']['audited_cases']} 例，必要事实状态：{json.dumps(analysis['extraction']['fact_status'],ensure_ascii=False)}；全部必要事实被卡片支持的案例：{analysis['extraction']['fully_supported_cases']}。审计只解释测评结果，不参与生产准入或修改卡片。",
        "", "| K | 相比无卡新增正确 | 相比无卡退步或不确定 | 答题输入 tokens | 失败事实分布 |", "|---:|---:|---:|---:|---|"])
    for row in analysis["arms"]:
        lines.append(f"| {row['k']} | {row['paired_gain']} | {row['paired_regression']} | {row['input_tokens']} | {json.dumps(row['failure_fact_stages'],ensure_ascii=False)} |")
    lines.extend(["", "共享库关键词召回包含较多跨项目候选。以下同项目名命中仅是实体诊断，不能代替语义相关性：",
        json.dumps([{key:row[key] for key in ('k','selected_cards','cards_mentioning_exact_project')} for row in analysis['arms']],ensure_ascii=False),
        "", "## 十四条生命周期的实际完成情况", "", "| 链 | 实际任务 | 初始卡 | 有召回任务 | 合并卡 | 效果标签 | 说明 |", "|---|---:|---:|---:|---:|---|---|"])
    for chain in analysis["lifecycle_chains"]:
        lines.append(f"| {chain['case_id']} | {chain['real_tasks']} | {chain['initial_cards']} | {chain['selected_tasks']} | {chain['merged_cards']} | {json.dumps(chain['effects'],ensure_ascii=False)} | {chain['interpretation']} |")
    effects=Counter()
    changes=[]
    for chain in analysis['lifecycle_chains']:
        effects.update(chain['effects'])
        changes.extend({"case_id":chain['case_id'],**row} for row in chain['rank_changes']
                       if row['initial_score']!=row['final_score'] or row['initial_rank']!=row['final_rank'])
    best=min((row for row in analysis['basic_subsets'] if row['subset']=='persistent'),
        key=lambda row:(-row['complete_correct'],row['forbidden_asserted'],row['input_tokens']))
    lines.extend(["", f"真实闭环效果标签：{json.dumps(dict(effects),ensure_ascii=False)}。unknown不充当正负次数；未达到门槛不能声称已验证停用。排序变化：", "", "```json",json.dumps(changes,ensure_ascii=False,indent=2),"```",
        "", "关系和生成的真实请求见原始调用。没有合并卡落库的链不能宣称真实合并收益或回退已验证。",
        "", "生命周期独立oracle状态："+analysis['real_lifecycle_oracle_validity'],json.dumps(analysis['real_lifecycle_oracle_issues'],ensure_ascii=False),
        "原始oracle、JEV和实际动作全部保留；这部分混淆矩阵不能解释为准确率，不能据此宣称误奖、误罚或淘汰门槛已验证。统计和排名变化只证明反馈进入了程序。",
        "", f"六组离线参数选择：{json.dumps(result.get('parameter_selection',{}),ensure_ascii=False)}。候选是否改进必须结合留出链；生产合并保持关闭。",
        "", "## 判读与核验", "", f"评分为便宜模型的一次盲评，包含不确定结果；引用核验不能消除所有语义误判。持续记忆题按正确数、禁止断言和输入成本排序，K={best['k']}居首（{best['complete_correct']}/{best['tasks']}），不能直接推为生产最佳值。",
        "优先修正更正信息未覆盖旧卡、经验来源引文缺失和项目实体匹配；目前扩大K主要增加输入，不能补回未提取的信息。",
        f"JEV首次真实校准{result['calibration']['passed']}/{len(calibration)}；原始失败保留。护栏回放另存calibration-local-guard-replay.json，没有将回放伪装成新实测。",
        f"请求完整性核验：{json.dumps(result.get('integrity',{}),ensure_ascii=False)}",
        "", "生产参数和生产合并开关保持原配置。评分先做独立语义判断，再核验原句引用；不以关键词出现代替语义正确。", ""])
    (output / "report.md").write_text("\n".join(lines), encoding="utf-8")
    return result
