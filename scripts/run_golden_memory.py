"""独立运行跨会话卡片测评；原黄金库只读，所有实验产物另存。"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime
import hashlib
import json
import logging
import os
from pathlib import Path
import random
import re
import sqlite3
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from golden_eval import (
    DATABASE, EvalStore, GRADE_PROMPT, digest,
    dumps, is_quota, rule_score, safe_error, validate_semantic,
)
from agent.core import provider
from agent.types.memory.extractor import MemoryExtractionConfig
from agent.types.memory.experience import MemoryExperienceConfig
from agent.core.memory.memory_experience_judge import SystemOneExperienceJudge
from agent.core.model.call_options import structured_call_options
from agent.core.model.doubao import DoubaoModel
from agent.core.storage.sqlite.memory_store import query_user_memories
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.types.memory.scope import IdentityScope
from agent.types.model import ModelResponse


from agent.types.eval.run_golden_memory import RunGoldenMemoryConfig
_CONFIG = RunGoldenMemoryConfig()

TIERS = _CONFIG.tiers
EXTRACTION_CONFIG = MemoryExtractionConfig(fragment_max_chars=_CONFIG.fragment_max_chars)
SCORER_VERSION = "memory-atomic-semantic-v1"
SOURCE_TABLES = ("dataset", "scenarios", "raw_versions", "messages", "checkpoints", "questions", "question_inputs")
COVERAGE_PROMPT = _CONFIG.coverage_prompt
QUESTION_PROMPT = _CONFIG.question_prompt


def redact_error(error):
    text = safe_error(error)
    for key, value in os.environ.items():
        if value and any(part in key for part in ("API_KEY", "PASSWORD", "SECRET")):
            text = text.replace(value, "[REDACTED]")
    return text


@contextmanager
def source_db(path):
    connection = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    try:
        yield connection
    finally:
        connection.close()


def source_fingerprint(path):
    result = hashlib.sha256()
    with source_db(path) as db:
        for table in SOURCE_TABLES:
            result.update(table.encode())
            for row in db.execute(f"SELECT * FROM {table} ORDER BY rowid"):
                result.update(dumps(tuple(row)).encode())
                result.update(b"\n")
    return result.hexdigest()


def backup_database(source, destination):
    """使用SQLite一致性备份，不能直接复制仍可能有WAL的运行库。"""
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise FileExistsError(f"拒绝覆盖已有实验副本：{destination}")
    with source_db(source) as incoming:
        target = sqlite3.connect(destination)
        try:
            incoming.backup(target)
        finally:
            target.close()


class MemoryEvalStore(EvalStore):
    """复用实际调用审计格式，但与原始黄金库、生产运行库分别存储。"""

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS questions(question_id TEXT PRIMARY KEY, question_json TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS raw_versions(raw_hash TEXT PRIMARY KEY, scenario_id TEXT NOT NULL, variant TEXT NOT NULL);
            """)
        super().initialize()
        with self.db() as db:
            present = {row[1] for row in db.execute("PRAGMA table_info(eval_tasks)")}
            columns = {
                "case_id": "TEXT", "scenario_id": "TEXT", "checkpoint_id": "TEXT",
                "requested_k": "INTEGER", "actual_k": "INTEGER", "candidate_count": "INTEGER",
                "input_hash": "TEXT", "cards_json": "TEXT", "runtime_path": "TEXT", "feedback_json": "TEXT",
            }
            for name, kind in columns.items():
                if name not in present:
                    db.execute(f"ALTER TABLE eval_tasks ADD COLUMN {name} {kind}")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS eval_cases(
                  case_id TEXT PRIMARY KEY, question_id TEXT NOT NULL REFERENCES questions,
                  scenario_id TEXT NOT NULL, variant TEXT NOT NULL, raw_hash TEXT NOT NULL,
                  checkpoint_id TEXT NOT NULL, end_seq INTEGER NOT NULL,
                  ranking_json TEXT, coverage_json TEXT, seed_path TEXT, status TEXT NOT NULL);
            """)

    def save_score(self, task_id, status, correct, rules, semantic=None):
        with self.db() as db:
            db.execute("""INSERT INTO eval_scores VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(task_id,version) DO UPDATE SET status=excluded.status,
                correct=excluded.correct,rule_json=excluded.rule_json,semantic_json=excluded.semantic_json,
                created_at=excluded.created_at WHERE eval_scores.status='unknown'""",
                (task_id, SCORER_VERSION, status, correct, dumps(rules),
                 dumps(semantic) if semantic is not None else None, time.time()))


class AuditedModel:
    """先记实际请求再调用；不在包装器内重试，不记录认证请求头。"""

    def __init__(self, store, task_id, stop, *, purpose, question=None, selected=(), context_tokens=_CONFIG.auditedmodel_context_tokens):
        self.delegate = DoubaoModel("deepseek-v4-flash")
        self.name, self.model_name = self.delegate.name, self.delegate.model_name
        self.supports_images = False
        self.store, self.task_id, self.stop, self.purpose = store, task_id, stop, purpose
        self.question, self.selected = question, tuple(selected)
        self.context_tokens = context_tokens

    def chat(self, messages, tools=None, **options):
        if self.stop.is_set():
            raise RuntimeError("evaluation_stopped")
        purpose = self.purpose
        options.setdefault("temperature", 0)
        options.setdefault("max_tokens", 1500 if purpose == "main" else 4096)
        for key, value in structured_call_options(self.delegate).items():
            options.setdefault(key, value)
        if purpose == "main":
            self._check_main_request(messages, tools, options)
        request = {"messages": messages, "tools": tools, "options": options}
        call_id = self.store.call_start(self.task_id, purpose, self, request)
        try:
            response = self.delegate.chat(messages, tools=tools, **options)
            if purpose == "main" and response.has_tool_calls:
                self.store.call_end(call_id, response, RuntimeError("unexpected_tool_call_in_card_only_evaluation"))
                raise RuntimeError("unexpected_tool_call_in_card_only_evaluation")
            self.store.call_end(call_id, response)
            return response
        except Exception as exc:
            if "response" not in locals():
                self.store.call_end(call_id, error=RuntimeError(redact_error(exc)))
            if is_quota(exc):
                self.stop.set()
            raise

    def _check_main_request(self, messages, tools, options):
        if tools:
            raise ValueError("无上下文实验禁止工具schema")
        users = [m for m in messages if m.get("role") == "user"]
        if len(users) != 1 or users[0].get("content") != self.question:
            raise ValueError("主请求必须只有本题用户问题，禁止携带历史")
        if any(m.get("role") not in {"system", "user"} for m in messages):
            raise ValueError("主请求混入了历史角色")
        system = "\n".join(m.get("content", "") or "" for m in messages if m.get("role") == "system")
        for card in self.selected:
            if card.rendered_content not in system:
                raise ValueError(f"卡片未完整进入实际请求：{card.card_id}")
        with self.store.db() as db:
            if db.execute("SELECT COUNT(*) FROM eval_calls WHERE task_id=? AND purpose='main'", (self.task_id,)).fetchone()[0]:
                raise ValueError("本条件已有主模型请求，禁止重复抽答")
            db.execute("UPDATE eval_tasks SET input_hash=? WHERE task_id=?", (digest(messages), self.task_id))


class AuditedJudgeClient:
    """记录真实JEV请求及HTTP响应，协议解析仍交给正式JEV。"""

    def __init__(self, store, task_id, stop, model):
        import httpx
        self.client = httpx.Client()
        self.store, self.task_id, self.stop = store, task_id, stop
        self.name, self.model_name = "systemone", model

    def post(self, url, *, json, headers, timeout):
        if self.stop.is_set():
            raise RuntimeError("evaluation_stopped")
        call_id = self.store.call_start(self.task_id, "memory_jev", self, {"url": url, "payload": json})
        try:
            response = self.client.post(url, json=json, headers=headers, timeout=timeout)
            try:
                body = response.json()
            except ValueError:
                body = {"raw_text": response.text}
            wrapped = ModelResponse(raw=body, usage=body.get("usage", {}) if isinstance(body, dict) else {})
            error = RuntimeError(f"http_{response.status_code}") if response.status_code >= 400 else None
            self.store.call_end(call_id, wrapped, error)
            if response.status_code in {402, 429}:
                self.stop.set()
            return response
        except Exception as exc:
            if "response" not in locals():
                self.store.call_end(call_id, error=RuntimeError(redact_error(exc)))
            raise

    def close(self):
        self.client.close()


def make_judge(store, task_id, stop):
    config = MemoryExperienceConfig()
    original = provider.build_experience_judge(config)
    if original is None:
        return None, None
    client = AuditedJudgeClient(store, task_id, stop, original._model)
    judge = SystemOneExperienceJudge(api_key=original._api_key, base_url=original._base_url,
        model=original._model, timeout=original._timeout, batch_size=MemoryExperienceConfig().judge_batch_size,
        client=client)
    return judge, client


def generate_questions(draft, output):
    """只用一次Flash改写问题；金标与证据保持原文核实结果，不由模型改写。"""
    path = output / "question_generation.json"
    payload = [{"question_id": q["question_id"], "question": q["text"],
                "required_facts": q["required_facts"], "reference_answer": q["reference_answer"]}
               for q in draft["questions"]]
    messages = [{"role": "system", "content": QUESTION_PROMPT}, {"role": "user", "content": dumps(payload)}]
    options = {"temperature": 0, "max_tokens": 8192, **structured_call_options(DoubaoModel("deepseek-v4-flash"))}
    request = {"messages": messages, "tools": None, "options": options}
    if path.exists():
        record = json.loads(path.read_text(encoding="utf-8"))
        if record["request_hash"] != digest(request) or record["status"] != "completed":
            raise RuntimeError("题目构建已有不同请求或未确认终态，禁止重复调用")
    else:
        record = {"purpose": "question_generation", "provider": "doubao", "model": "deepseek-v4-flash",
            "request": request, "request_hash": digest(request), "started_at": time.time(), "status": "running"}
        path.write_text(dumps(record), encoding="utf-8")
        try:
            response = DoubaoModel("deepseek-v4-flash").chat(messages, **options)
            record.update(status="completed", finished_at=time.time(), response=response.raw,
                text=response.text, usage=response.usage, finish_reason=response.finish_reason)
        except Exception as exc:
            record.update(status="failed", finished_at=time.time(), error=redact_error(exc), usage=None)
            raise
        finally:
            path.write_text(dumps(record), encoding="utf-8")
    if record.get("finish_reason") == "length":
        raise ValueError("问题构建输出截断，不能作为冻结题库")
    body = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", record["text"].strip()))
    proposals = body.get("questions")
    expected = {q["question_id"] for q in draft["questions"]}
    if not isinstance(proposals, list) or len(proposals) != len(expected) or {p.get("question_id") for p in proposals} != expected:
        raise ValueError("问题构建缺少题目或包含未知ID")
    texts = {p["question_id"]: p.get("question") for p in proposals}
    dataset = json.loads(dumps(draft))
    for question in dataset["questions"]:
        text = texts[question["question_id"]]
        if not isinstance(text, str) or not 10 <= len(text) <= 400:
            raise ValueError("构建的问题长度或类型无效")
        # 禁止把标准答案中的数字和精确标识直接注入新问题。
        anchors = re.findall(r"\d+(?:\.\d+)*|[A-Za-z][A-Za-z0-9_.-]{2,}", question["reference_answer"])
        leaked = [a for a in anchors if a in text and a not in question["text"]]
        if leaked:
            raise ValueError(f"问题直接透露了答案标识：{question['question_id']} {leaked}")
        question["text"] = text
    dataset["question_generator"] = {"provider": "doubao", "model": "deepseek-v4-flash",
        "request_hash": record["request_hash"], "gold_labels_unchanged": True}
    dataset.pop("content_hash", None)
    dataset["content_hash"] = digest(dataset)
    frozen = output / "questions.json"
    if frozen.exists():
        if json.loads(frozen.read_text(encoding="utf-8")) != dataset:
            raise ValueError("已有冻结题库不同，禁止覆盖")
    else:
        frozen.write_text(json.dumps(dataset, ensure_ascii=False, indent=2), encoding="utf-8")
    return dataset


def import_question_call(store, run_id, output):
    """将题库冻结前的真实调用账单纳入同一报告，不重复执行或重复计费。"""
    from golden_eval import normalized_usage, pack
    record = json.loads((output / "question_generation.json").read_text(encoding="utf-8"))
    call_id = digest([run_id, "question_generation", record["request_hash"]])[:24]
    incoming, outgoing = normalized_usage(record.get("usage") or {})
    with store.db() as db:
        task_id = db.execute("SELECT task_id FROM eval_tasks WHERE run_id=? AND condition='bootstrap' ORDER BY rowid LIMIT 1", (run_id,)).fetchone()[0]
        db.execute("""INSERT OR IGNORE INTO eval_calls(call_id,task_id,purpose,provider,model,request_z,
            response_json,usage_json,input_tokens,output_tokens,status,error,started_at,finished_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (call_id,task_id,"question_generation",record["provider"],record["model"],
                pack(record["request"]), dumps(record.get("response")),dumps(record.get("usage")),incoming,outgoing,
                record["status"],record.get("error"),record["started_at"],record.get("finished_at")))


def frozen_config(args, dataset):
    files = sorted([*ROOT.glob("agent/core/**/*.py"), *ROOT.glob("agent/types/**/*.py"),
        *ROOT.glob("scripts/*golden_memory*.py"), ROOT / "scripts/golden_eval.py"])
    hashes = {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in files}
    return dict(source_sha256=source_fingerprint(args.database), questions_sha256=digest(dataset),
        files=hashes, code_sha256=digest(hashes),
        tiers=list(TIERS), planned_cases=30, planned_answers=180,
        provider="doubao", model="deepseek-v4-flash", main_url=provider.DOUBAO_BASE_URL,
        judge_model=provider.JEV_MODEL, judge_url=provider.JEV_BASE_URL,
        context_tokens=args.context_tokens, output_tokens=_CONFIG.frozen_config_output_tokens, temperature=_CONFIG.frozen_config_temperature, max_iterations=_CONFIG.frozen_config_max_iterations, retries=_CONFIG.frozen_config_retries,
        extraction=asdict(EXTRACTION_CONFIG), extraction_schedule="checkpoint_delta_only",
        experience=asdict(MemoryExperienceConfig()),
        source_mode="independent_long_short", answer_context="question_and_cards_only",
        embedding=False, merge=False, scorer=SCORER_VERSION,
        grade_prompt_sha256=digest(GRADE_PROMPT), coverage_prompt_sha256=digest(COVERAGE_PROMPT),
        question_prompt_sha256=digest(QUESTION_PROMPT), seed=20261016)


def initialize_run(store, run_id, dataset, config):
    from golden_memory_questions import select_pilot_cases
    pilot = select_pilot_cases(dataset)
    questions = {q["question_id"]: q for q in dataset["questions"]}
    with store.db() as db:
        existing = db.execute("SELECT fingerprint FROM eval_runs WHERE run_id=?", (run_id,)).fetchone()
        if existing:
            if existing[0] != digest(config):
                raise ValueError("代码、配置或题库已改变；请使用新的run-id与输出目录")
            return
        if db.execute("SELECT COUNT(*) FROM eval_runs").fetchone()[0]:
            raise ValueError("每个输出目录只承载一个冻结实验")
        for question in dataset["questions"]:
            db.execute("INSERT INTO questions VALUES(?,?)", (question["question_id"], dumps(question)))
        for case in dataset["cases"]:
            db.execute("INSERT OR IGNORE INTO raw_versions VALUES(?,?,?)", (case["raw_hash"], case["scenario_id"], case["variant"]))
        db.execute("INSERT INTO eval_runs VALUES(?,?,?,?,?,?,?)", (run_id, digest(config), dumps(config), "prepared", None, time.time(), None))
        for case in pilot:
            db.execute("""INSERT INTO eval_cases(case_id,question_id,scenario_id,variant,raw_hash,checkpoint_id,end_seq,status)
                VALUES(?,?,?,?,?,?,?,'pending')""", tuple(case[k] for k in ("case_id", "question_id", "scenario_id", "variant", "raw_hash", "checkpoint_id", "end_seq")))
            for k in (None, *TIERS):
                condition = "bootstrap" if k is None else f"k{k}"
                task_id = digest([run_id, case["case_id"], condition])[:24]
                db.execute("""INSERT INTO eval_tasks(task_id,run_id,question_id,raw_hash,variant,condition,status,
                    case_id,scenario_id,checkpoint_id,requested_k) VALUES(?,?,?,?,?,?,'pending',?,?,?,?)""",
                    (task_id, run_id, case["question_id"], case["raw_hash"], case["variant"], condition,
                     case["case_id"], case["scenario_id"], case["checkpoint_id"], k))


def load_source_rows(database, case):
    with source_db(database) as db:
        return [json.loads(r[0]) for r in db.execute("SELECT message_json FROM messages WHERE raw_hash=? AND seq<=? ORDER BY seq", (case["raw_hash"], case["end_seq"]))]


def scope_for(run_id, case):
    return IdentityScope(user_id=f"{run_id}:{case['scenario_id']}:{case['variant']}")


def case_file_key(case):
    """逻辑ID含冒号；磁盘文件使用固定摘要以适配Windows。"""
    return digest(case["case_id"])[:24]


def all_active_cards(storage, scope, as_of_ms):
    with storage.db.read() as db:
        return query_user_memories(db,
            "scope_key=? AND status='active' AND (valid_from IS NULL OR valid_from<=?) AND (valid_until IS NULL OR valid_until>?)",
            (scope.storage_key, as_of_ms, as_of_ms))


def ensure_seed(store, run_id, case, question, args, stop):
    from golden_memory_runtime import bootstrap_checkpoint, rank_case_cards
    with store.db() as db:
        state = dict(db.execute("SELECT * FROM eval_cases WHERE case_id=?", (case["case_id"],)).fetchone())
        task = dict(db.execute("SELECT * FROM eval_tasks WHERE case_id=? AND condition='bootstrap'", (case["case_id"],)).fetchone())
    if state["status"] == "ready":
        return Path(state["seed_path"])
    if task["status"] != "pending":
        raise RuntimeError(f"建卡已尝试且未形成成功快照，禁止静默重复计费：{task['task_id']}")
    scope = scope_for(run_id, case)
    timeline = args.output / "timelines" / (case["raw_hash"] + ".db")
    seed = args.output / "seeds" / (case_file_key(case) + ".db")
    from agent.types.memory.review_scheduler import MemoryScheduleConfig
    storage = RuntimeStorage.open(timeline, memory_schedule_config=MemoryScheduleConfig(automatic=_CONFIG.ensure_seed_automatic))
    rows = load_source_rows(args.database, case)
    with store.db() as db:
        db.execute("UPDATE eval_tasks SET status='running',started_at=? WHERE task_id=?", (time.time(), task["task_id"]))
    try:
        model = AuditedModel(store, task["task_id"], stop, purpose="memory_extract")
        result = bootstrap_checkpoint(storage, scope, rows, raw_hash=case["raw_hash"], end_seq=case["end_seq"],
            checkpoint_id=case["checkpoint_id"], model=model, extraction_config=EXTRACTION_CONFIG)
        store.event(task["task_id"], "bootstrap_completed", asdict(result))
        if not result.ok:
            raise RuntimeError(f"建卡作业未全部完成：{dumps(asdict(result))[:1400]}")
        ranked = rank_case_cards(storage, scope, question["text"], result.imported.as_of_ms)
        manifests = [r.as_dict() for r in ranked]
        cards = all_active_cards(storage, scope, result.imported.as_of_ms)
        card_path = args.output / "cards" / (case_file_key(case) + ".json")
        card_path.parent.mkdir(parents=True, exist_ok=True)
        card_path.write_text(dumps({"case": case, "as_of_ms": result.imported.as_of_ms,
            "cards": [c.model_dump(mode="json") for c in cards], "ranking": manifests, "bootstrap": asdict(result)}), encoding="utf-8")
        backup_database(timeline, seed)
        with store.db() as db:
            db.execute("UPDATE eval_cases SET status='ready',seed_path=?,ranking_json=? WHERE case_id=?", (str(seed.resolve()), dumps(manifests), case["case_id"]))
            db.execute("UPDATE eval_tasks SET status='answered',answer='',result_json=?,actual_k=?,candidate_count=?,finished_at=? WHERE task_id=?",
                (dumps(asdict(result)), len(cards), len(ranked), time.time(), task["task_id"]))
        print(dumps({"event": "seed_ready", "case_id": case["case_id"], "cards": len(cards), "candidates": len(ranked), "jobs": result.processed_jobs}), flush=True)
        return seed
    except Exception as exc:
        with store.db() as db:
            db.execute("UPDATE eval_tasks SET status='failed',error=?,finished_at=? WHERE task_id=?", (redact_error(exc), time.time(), task["task_id"]))
        raise


def check_quote(quote, content):
    def plain(text):
        return re.sub(r"\s+", " ", text.replace("`", "").replace("**", "")).strip()
    return bool(quote) and (quote in content or plain(quote) in plain(content))


def evaluate_coverage(store, case, question, seed, args, stop):
    """只对冻结卡片做独立事实覆盖审计，不将金标传给提取或答题模型。"""
    from agent.core.prompt.renderers import render_card
    with store.db() as db:
        state = dict(db.execute("SELECT * FROM eval_cases WHERE case_id=?", (case["case_id"],)).fetchone())
        task_id = db.execute("SELECT task_id FROM eval_tasks WHERE case_id=? AND condition='bootstrap'", (case["case_id"],)).fetchone()[0]
        if state["coverage_json"]:
            return
    storage = RuntimeStorage.open(seed)
    card_data = json.loads((args.output / "cards" / (case_file_key(case) + ".json")).read_text(encoding="utf-8"))
    cards = all_active_cards(storage, scope_for(args.run_id, case), card_data["as_of_ms"])
    rendered = {card.card_id: render_card(card) for card in cards}
    facts = question["required_facts"]
    result = {"version": "memory-coverage-v1", "status": "unknown", "all_cards": {}, "selected": {}}
    try:
        if not cards:
            body = {"facts": [{"id": f["id"], "status": "absent", "supports": []} for f in facts], "reason": "没有有效卡片"}
        else:
            payload = {"question": question["text"], "reference_answer": question["reference_answer"],
                "required_facts": facts, "cards": [{"card_id": identity, "content": content} for identity, content in rendered.items()]}
            messages = [{"role": "system", "content": COVERAGE_PROMPT}, {"role": "user", "content": dumps(payload)}]
            response = AuditedModel(store, task_id, stop, purpose="coverage").chat(messages, max_tokens=_CONFIG.evaluate_coverage_max_tokens)
            body = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", response.text.strip()))
            if response.finish_reason == "length":
                raise ValueError("覆盖审计输出被截断")
        expected = {f["id"] for f in facts}
        values = body.get("facts", [])
        if len(values) != len(expected) or {v.get("id") for v in values} != expected:
            raise ValueError("覆盖审计事实集合不完整")
        for fact in values:
            if fact.get("status") not in {"present", "absent", "uncertain"}:
                raise ValueError("覆盖审计状态无效")
            supports = fact.get("supports")
            if not isinstance(supports, list) or (fact["status"] == "present" and not supports):
                raise ValueError("覆盖审计缺少支持")
            if fact["status"] != "present" and supports:
                raise ValueError("覆盖审计状态和支持矛盾")
            for support in supports:
                if support.get("card_id") not in rendered or not check_quote(support.get("quote", ""), rendered[support["card_id"]]):
                    raise ValueError("覆盖审计引用不是卡片原文")
        result["all_cards"] = body
        result["status"] = "known" if all(v["status"] != "uncertain" for v in values) else "unknown"
        ranking = json.loads(state["ranking_json"])
        for k in TIERS:
            selected = {r["card_id"] for r in ranking[:k]}
            selected_facts = []
            for fact in values:
                supports = [s for s in fact["supports"] if s["card_id"] in selected]
                selected_facts.append({"id": fact["id"], "status": "present" if supports else ("uncertain" if fact["status"] == "uncertain" else "absent"), "supports": supports})
            result["selected"][str(k)] = {"facts": selected_facts}
    except Exception as exc:
        result["error"] = redact_error(exc)
        store.event(task_id, "coverage_error", {"error": redact_error(exc)})
    with store.db() as db:
        db.execute("UPDATE eval_cases SET coverage_json=? WHERE case_id=?", (dumps(result), case["case_id"]))


def score_answer(store, task_id, question, stop):
    with store.db() as db:
        task = dict(db.execute("SELECT * FROM eval_tasks WHERE task_id=?", (task_id,)).fetchone())
        if db.execute("SELECT 1 FROM eval_scores WHERE task_id=? AND version=?", (task_id, SCORER_VERSION)).fetchone():
            return
    rules = rule_score(question, task["answer"])
    store.save_score(task_id, "unknown", None, rules)
    if task["status"] == "failed":
        store.save_score(task_id, "known", 0, rules, {"reason": "执行失败", "error": task["error"]})
        return
    payload = {k: question[k] for k in ("text", "reference_answer", "required_facts", "forbidden_claims")}
    payload["answer"] = task["answer"]
    try:
        response = AuditedModel(store, task_id, stop, purpose="scoring").chat([
            {"role": "system", "content": GRADE_PROMPT}, {"role": "user", "content": dumps(payload)}], max_tokens=_CONFIG.score_answer_max_tokens)
        data = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", response.text.strip()))
        if response.finish_reason == "length":
            raise ValueError("评分输出被截断")
        status, correct = validate_semantic(question, task["answer"] or "", data)
        store.save_score(task_id, status, correct, rules, data)
    except Exception as exc:
        store.event(task_id, "grading_error", {"error": redact_error(exc)})


def run_answer(store, case, question, seed, k, args, stop):
    from golden_memory_runtime import answer_once, drain_feedback, rank_case_cards
    with store.db() as db:
        task = dict(db.execute("SELECT * FROM eval_tasks WHERE case_id=? AND requested_k=?", (case["case_id"], k)).fetchone())
    if task["status"] in {"answered", "failed"}:
        score_answer(store, task["task_id"], question, stop)
        return
    if task["status"] != "pending":
        raise RuntimeError("存在未确认终态的主模型任务，禁止重复调用")
    runtime = args.output / "answers" / (task["task_id"] + ".db")
    backup_database(seed, runtime)
    storage = RuntimeStorage.open(runtime)
    scope = scope_for(args.run_id, case)
    card_data = json.loads((args.output / "cards" / (case_file_key(case) + ".json")).read_text(encoding="utf-8"))
    ranked = rank_case_cards(storage, scope, question["text"], card_data["as_of_ms"])
    with store.db() as db:
        original = json.loads(db.execute("SELECT ranking_json FROM eval_cases WHERE case_id=?", (case["case_id"],)).fetchone()[0])
        if [r.as_dict() for r in ranked] != original:
            raise ValueError("实验副本排序与冻结候选不一致")
        selected = ranked[:k]
        db.execute("UPDATE eval_tasks SET status='running',started_at=?,actual_k=?,candidate_count=?,cards_json=?,runtime_path=? WHERE task_id=?",
            (time.time(), len(selected), len(ranked), dumps([r.as_dict() for r in selected]), str(runtime.resolve()), task["task_id"]))
    try:
        model = AuditedModel(store, task["task_id"], stop, purpose="main", question=question["text"], selected=selected, context_tokens=args.context_tokens)
        run = answer_once(storage, scope, question["text"], selected, model,
            context_tokens=args.context_tokens, output_tokens=_CONFIG.run_answer_output_tokens)
        store.save_answer(task["task_id"], run.result)
        store.event(task["task_id"], "answer_saved", {"turn_id": run.turn_id, "completed": run.result.completed})
        judge, client = make_judge(store, task["task_id"], stop)
        try:
            feedback = asdict(drain_feedback(storage, judge, f"{model.name}:{model.model_name}")) if judge else {"status": "unconfigured"}
            feedback["decisions"] = [asdict(job) for job in storage.memory_jobs.list(job_type="reflection")]
            with store.db() as db:
                db.execute("UPDATE eval_tasks SET feedback_json=? WHERE task_id=?", (dumps(feedback), task["task_id"]))
        finally:
            if client:
                client.close()
    except Exception as exc:
        with store.db() as db:
            current = db.execute("SELECT status FROM eval_tasks WHERE task_id=?", (task["task_id"],)).fetchone()[0]
            if current != "answered":
                db.execute("UPDATE eval_tasks SET status='failed',error=?,finished_at=? WHERE task_id=?", (redact_error(exc), time.time(), task["task_id"]))
            else:
                store.event(task["task_id"], "feedback_error", {"error": redact_error(exc)})
        if is_quota(exc):
            stop.set()
    score_answer(store, task["task_id"], question, stop)
    with store.db() as db:
        state = dict(db.execute("SELECT status,actual_k,input_hash,error FROM eval_tasks WHERE task_id=?", (task["task_id"],)).fetchone())
    print(dumps({"event": "answer_finished", "case_id": case["case_id"], "k": k, **state}), flush=True)


def write_preflight(store, dataset, args):
    from golden_memory_questions import select_pilot_cases
    cases = select_pilot_cases(dataset)
    total_chars = 0
    raw_sizes = []
    seen = set()
    for case in cases:
        if case["raw_hash"] in seen:
            continue
        seen.add(case["raw_hash"])
        with source_db(args.database) as db:
            rows = [json.loads(r[0]) for r in db.execute("SELECT message_json FROM messages WHERE raw_hash=? ORDER BY seq", (case["raw_hash"],))]
        size = sum(len(r.get("content") or "") for r in rows)
        total_chars += size
        raw_sizes.append({"scenario_id": case["scenario_id"], "variant": case["variant"], "raw_hash": case["raw_hash"],
            "source_chars": size,
            "messages": len(rows), "user_messages": sum(r["role"] == "user" for r in rows)})
    result = {"question_count": len(dataset["questions"]), "case_count": len(dataset["cases"]),
        "pilot_cases": len(cases), "tiers": list(TIERS), "planned_answers": len(cases) * len(TIERS),
        "source_chars_once": total_chars, "timelines": raw_sizes,
        "note": "字数不是实际tokens；分组、旧卡、双审与修复开销另计。真实用量以服务端usage为准。"}
    (args.output / "preflight.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


def run(args):
    from golden_memory_questions import freeze_question_dataset, select_pilot_cases
    from report_golden_memory import build_report, write_report
    args.database, args.output = args.database.resolve(), args.output.resolve()
    if args.output == args.database.parent or args.output == ROOT / "data":
        raise ValueError("请为独立实验选择专用输出目录")
    args.output.mkdir(parents=True, exist_ok=True)
    store = MemoryEvalStore(args.output / "results.db")
    store.initialize()
    if args.report_only:
        report = build_report(store.path, args.run_id)
        write_report(report, args.output)
        print(dumps({"event": "report_written", "output": str(args.output)}), flush=True)
        return
    draft = freeze_question_dataset(args.database, args.output / "questions-draft.json")
    if args.prepare_only:
        preflight = write_preflight(store, draft, args)
        print(dumps({"event": "offline_prepared", **preflight}), flush=True)
        return
    if not provider.DOUBAO_API_KEY:
        raise ValueError("当前方舟模型密钥未配置")
    dataset = generate_questions(draft, args.output)
    config = frozen_config(args, dataset)
    initialize_run(store, args.run_id, dataset, config)
    import_question_call(store, args.run_id, args.output)
    preflight = write_preflight(store, dataset, args)
    print(dumps({"event": "prepared", **preflight}), flush=True)
    with store.db() as db:
        if db.execute("SELECT COUNT(*) FROM eval_calls WHERE status='running'").fetchone()[0]:
            raise RuntimeError("有未确认完成的调用；先核对状态，不能自动重新计费")
        db.execute("UPDATE eval_runs SET status='running',stop_reason=NULL WHERE run_id=?", (args.run_id,))
    stop = threading.Event()
    questions = {q["question_id"]: q for q in dataset["questions"]}
    cases = select_pilot_cases(dataset)
    first = [c for scene in ("python_env_02", "code_debug_02") for c in cases
             if c["scenario_id"] == scene and c["variant"] == "short" and c["checkpoint_id"] == "cp1"]
    cases = first + [c for c in cases if c["case_id"] not in {f["case_id"] for f in first}]
    if args.case_limit is not None:
        cases = cases[:args.case_limit]
    reason = None
    try:
        for index, case in enumerate(cases):
            if stop.is_set():
                reason = "额度或限流停止派发"
                break
            question = questions[case["question_id"]]
            seed = ensure_seed(store, args.run_id, case, question, args, stop)
            evaluate_coverage(store, case, question, seed, args, stop)
            # 固定随机顺序，避免各档始终在相同服务时序位置。
            tiers = list(TIERS)
            random.Random(int(digest(case["case_id"])[:12], 16)).shuffle(tiers)
            for k in tiers:
                if stop.is_set():
                    break
                run_answer(store, case, question, seed, k, args, stop)
            if index == 1:
                with store.db() as db:
                    smoke = list(db.execute("SELECT status,error FROM eval_tasks WHERE case_id IN (?,?) AND requested_k IS NOT NULL", tuple(c["case_id"] for c in first)))
                if any(t["status"] != "answered" for t in smoke):
                    raise RuntimeError("首两个案例的六档出现执行失败，停止扩大；答案与用量已保留")
                print(dumps({"event": "smoke_passed", "cases": 2, "answers": 12}), flush=True)
            report = build_report(store.path, args.run_id)
            write_report(report, args.output)
    except BaseException as exc:
        reason = redact_error(exc)
        if isinstance(exc, KeyboardInterrupt):
            reason = "用户中断；已保存已完成调用"
        raise
    finally:
        source_unchanged = source_fingerprint(args.database) == config["source_sha256"]
        with store.db() as db:
            pending = db.execute("SELECT COUNT(*) FROM eval_tasks WHERE run_id=? AND requested_k IS NOT NULL AND status NOT IN ('answered','failed')", (args.run_id,)).fetchone()[0]
            terminal = "complete" if pending == 0 and not reason and source_unchanged else ("stopped" if reason else "partial")
            if not source_unchanged:
                reason = "源题库指纹变化，实验不可作为冻结输入对照"
                terminal = "failed"
            db.execute("UPDATE eval_runs SET status=?,stop_reason=?,finished_at=? WHERE run_id=?", (terminal, reason, time.time(), args.run_id))
        report = build_report(store.path, args.run_id)
        report["source_unchanged"] = source_unchanged
        write_report(report, args.output)
        print(dumps({"event": "run_finished", "status": terminal, "stop_reason": reason, "pending_answers": pending}), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=DATABASE)
    parser.add_argument("--output", type=Path, default=ROOT / "data/evals/golden-memory-20261016-v1")
    parser.add_argument("--run-id", default="golden-memory-20261016-v1")
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument("--report-only", action="store_true")
    parser.add_argument("--case-limit", type=int, choices=range(1, 31))
    parser.add_argument("--context-tokens", type=int, default=_CONFIG.context_tokens)
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)
    run(args)


if __name__ == "__main__":
    main()
