"""日常记忆评测的只读展示；只访问已登记目录，不启动模型或运行任务。"""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3

from scripts.golden_data import DataNotFound


def _decoded(value, default=None):
    return json.loads(value) if value else default


class DailyEvalView:
    def __init__(self, root):
        self.root = Path(root).resolve()

    def _registered(self):
        registered = {}
        for folder in sorted(self.root.glob("daily-memory-*")):
            # 目录必须位于登记根目录，参数不能变成任意文件路径。
            if folder.resolve().parent != self.root or not (folder / "results.db").is_file():
                continue
            try:
                definition = json.loads((folder / "dataset.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            identity = definition.get("dataset_id")
            if isinstance(identity, str) and identity and isinstance(definition.get("cases"), list):
                registered.setdefault(identity, (folder, definition))
        return registered

    def datasets(self):
        return [dict(dataset_id=identity, kind="daily", title=definition.get("title", identity),
                     version=definition.get("version"), case_count=len(definition["cases"]))
                for identity, (_, definition) in self._registered().items()]

    def _dataset(self, dataset_id):
        value = self._registered().get(dataset_id)
        if value is None:
            raise DataNotFound("日常评测数据集未登记")
        return value

    @contextmanager
    def _connection(self, folder):
        db = sqlite3.connect((folder / "results.db").resolve().as_uri() + "?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        try:
            yield db
        finally:
            db.close()

    def overview(self, dataset_id):
        folder, definition = self._dataset(dataset_id)
        cases = definition["cases"]
        with self._connection(folder) as db:
            tasks = [dict(row) for row in db.execute(
                "SELECT task_id,case_id,suite,arm,step,requested_k,actual_k,status,reused_from,"
                "json_extract(result_json,'$.score.complete_correct') correct,"
                "json_extract(result_json,'$.passed') passed FROM daily_tasks ORDER BY rowid")]
            calls = [dict(row) for row in db.execute("""SELECT phase,COUNT(*) calls,
                SUM(input_tokens) input_tokens,SUM(output_tokens) output_tokens,
                SUM(input_tokens IS NULL) missing_input_usage,SUM(output_tokens IS NULL) missing_output_usage,
                SUM(status='failed') failed FROM daily_calls GROUP BY phase""")]
        scenario_counts = Counter(case["scenario_id"] for case in cases)
        scenarios = []
        for raw in definition.get("scenarios", []):
            scene = dict(raw) if isinstance(raw, dict) else dict(scenario_id=raw, title=raw)
            scene.setdefault("title", scene["scenario_id"])
            scene.setdefault("category", "日常场景")
            scene["case_count"] = scenario_counts[scene["scenario_id"]]
            scenarios.append(scene)
        if not scenarios:
            scenarios = [dict(scenario_id=identity, title=identity, category="日常场景", case_count=count)
                         for identity, count in scenario_counts.items()]
        try:
            run = json.loads((folder / "run.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            run = dict(run_id=dataset_id, status="尚未运行")
        return dict(dataset={key: value for key, value in definition.items() if key not in {"cases", "scenarios"}},
                    run=run, scenarios=scenarios, cases=[{key: value for key, value in case.items()
                    if key not in {"turns", "history"}} for case in cases], tasks=tasks, calls=calls,
                    counts=dict(scenarios=len(scenarios), cases=len(cases), tasks=len(tasks),
                                answered=sum(task["status"] in {"answered", "completed", "passed", "failed"} for task in tasks)),
                    categories=[dict(name=name, scenes=count) for name, count in Counter(
                        scene["category"] for scene in scenarios).items()])

    def case(self, dataset_id, case_id):
        folder, definition = self._dataset(dataset_id)
        case = next((case for case in definition["cases"] if case["case_id"] == case_id), None)
        if case is None:
            raise DataNotFound("日常评测案例不存在")
        with self._connection(folder) as db:
            tasks = [dict(row) for row in db.execute("""SELECT task_id,case_id,suite,arm,step,requested_k,
                actual_k,status,answer,result_json,reused_from FROM daily_tasks WHERE case_id=? ORDER BY rowid""", (case_id,))]
        for task in tasks:
            task["result"] = _decoded(task.pop("result_json"), {})
        from scripts.daily_memory_reporting import safe_name
        path = folder / "sources" / safe_name(case_id) / "runtime.db"
        if not path.exists() and "source_case" in case:
            path = folder / "lifecycles" / safe_name(case_id) / "source/runtime.db"
        source_turns = []
        if path.is_file() and path.resolve().is_relative_to(folder.resolve()):
            with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as db:
                db.execute("PRAGMA query_only=ON")
                names = {row[1] for row in db.execute("PRAGMA table_info(tool_calls)")}
                for raw, in db.execute("SELECT turn_json FROM turns ORDER BY sequence_no"):
                    turn = json.loads(raw)
                    messages = {row[0]: json.loads(row[1]) for row in db.execute(
                        "SELECT message_id,message_json FROM messages WHERE turn_id=?", (turn["turn_id"],))}
                    if "tool_call_json" in names:
                        tools = [json.loads(row[0]) for row in db.execute(
                            "SELECT tool_call_json FROM tool_calls WHERE trajectory_id=?", (turn["turn_id"],))]
                    else:
                        text_sql = "result_text" if "result_text" in names else "json_extract(result_json,'$.text')"
                        tools = [dict(zip(
                            ("tool_name", "arguments_json", "result_text", "error_text", "status"), row))
                            for row in db.execute(
                            f"SELECT tool_name,arguments_json,{text_sql},error_text,status "
                            "FROM tool_calls WHERE turn_id=?", (turn["turn_id"],))]
                    source_turns.append({**turn, "user_text":messages.get(turn["user_message_id"],{}).get("content_text"),
                        "assistant_text":"\n".join(messages.get(identity,{}).get("content_text") or "" for identity in turn["assistant_message_ids"]),
                        "tool_results":tools})
        return dict(case=case, tasks=tasks, source_turns=source_turns)

    def task(self, dataset_id, task_id):
        folder, _ = self._dataset(dataset_id)
        with self._connection(folder) as db:
            row = db.execute("SELECT * FROM daily_tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None:
                raise DataNotFound("日常评测任务不存在")
            task = dict(row)
            calls = [dict(row) for row in db.execute(
                "SELECT * FROM daily_calls WHERE task_id=? ORDER BY started_at,rowid", (task_id,))]
            preparation = [dict(row) for row in db.execute("""SELECT c.* FROM daily_calls c
                JOIN daily_tasks t ON t.task_id=c.task_id WHERE c.case_id=? AND c.task_id!=?
                AND t.suite IN ('source','extraction') ORDER BY c.started_at,c.rowid""", (task["case_id"], task_id))]
        result = _decoded(task.pop("result_json"), {})
        reused = result.get("reused_task_from")
        if reused and reused.get("dataset_id") != dataset_id:
            upstream, _ = self._dataset(reused["dataset_id"])
            with self._connection(upstream) as db:
                previous = [dict(row) for row in db.execute(
                    "SELECT * FROM daily_calls WHERE task_id=? ORDER BY started_at,rowid", (reused["task_id"],))]
            for call in previous:
                call["reused_from_dataset"] = reused["dataset_id"]
            calls.extend(previous)
        for call in [*calls, *preparation]:
            for field in ("request", "response", "usage"):
                call[field] = _decoded(call.pop(field + "_json"), None)
        unavailable = {key: "此阶段未运行或未保存，不能从其他内容推断。"
                       for key in ("context", "anchor", "context_jev", "cards", "card_jev", "rankings", "counts_before", "counts_after")
                       if result.get(key) is None}
        return dict(task=task, result=result, calls=calls, preparation_calls=preparation, unavailable=unavailable)

    def source(self, dataset_id, card_id, source_type, source_id):
        """仅从已登记运行库解析卡片已持有的引用，不接受客户端文件路径。"""
        folder, _ = self._dataset(dataset_id)
        paths = [folder / "pool/runtime.db", *sorted((folder / "sources").glob("*/runtime.db")),
                 *sorted((folder / "lifecycles").glob("*/source/runtime.db"))]
        for path in paths:
            if not path.is_file() or not path.resolve().is_relative_to(folder.resolve()):
                continue
            with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as db:
                db.execute("PRAGMA query_only=ON")
                columns={row[1] for row in db.execute("PRAGMA table_info(memory_cards)")}
                if "source_refs_json" in columns:
                    row=db.execute("SELECT source_refs_json FROM memory_cards WHERE card_id=?",(card_id,)).fetchone()
                    references=json.loads(row[0]) if row else []
                    if not any(r.get("source_type")==source_type and r.get("source_id")==source_id for r in references):
                        continue
                    ref=(None,None)
                else:
                    # 旧归档只读其原表，不转换为当前卡片类型。
                    ref=db.execute("SELECT source_hash,observed_at FROM memory_evidence WHERE card_id=? AND source_type=? AND source_id=?",
                        (card_id,source_type,source_id)).fetchone()
                    if not ref:
                        continue
                if source_type == "message":
                    names = {item[1] for item in db.execute("PRAGMA table_info(messages)")}
                    if "message_json" in names:
                        row = db.execute("SELECT message_json FROM messages WHERE message_id=?", (source_id,)).fetchone()
                    else:
                        row = db.execute(
                            "SELECT message_id,role,content_text,source_type,turn_id FROM messages WHERE message_id=?",
                            (source_id,)).fetchone()
                        if row:
                            row = (json.dumps({
                                "message_id": row[0], "role": row[1], "content_text": row[2],
                                "source_type": row[3], "turn_id": row[4],
                            }, ensure_ascii=False),)
                elif source_type == "tool_call":
                    names = {item[1] for item in db.execute("PRAGMA table_info(tool_calls)")}
                    if "tool_call_json" in names:
                        row = db.execute("SELECT tool_call_json FROM tool_calls WHERE tool_call_id=?", (source_id,)).fetchone()
                    else:
                        text_sql = "result_text" if "result_text" in names else "json_extract(result_json,'$.text')"
                        row = db.execute(
                            f"SELECT {text_sql},error_text,status,arguments_json,result_json "
                            "FROM tool_calls WHERE tool_call_id=?", (source_id,)).fetchone()
                        if row:
                            row = (json.dumps(dict(zip(
                                ("result_text", "error_text", "status", "arguments_json", "result_json"),
                                row)), ensure_ascii=False),)
                else:
                    raise DataNotFound("不支持的证据类型")
                if row:
                    return dict(card_id=card_id, source_type=source_type, source_id=source_id,
                        source_hash=ref[0], observed_at=ref[1], source=json.loads(row[0]))
        raise DataNotFound("该卡片没有此来源引用或原文尚未归档")
