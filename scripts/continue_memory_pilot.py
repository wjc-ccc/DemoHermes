"""在冻结接口上并行两条独立历史时间线，续跑同一批卡片测评。"""
from __future__ import annotations

import argparse
import ast
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections import defaultdict
import hashlib
import json
from pathlib import Path
import sys
import subprocess
import threading
import time
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from run_golden_memory import (
    MemoryEvalStore, dumps, ensure_seed, evaluate_coverage,
    redact_error, run_answer, source_fingerprint,
)
from golden_memory_questions import select_pilot_cases
from report_golden_memory import build_report, write_report


def verify_frozen_code(files):
    """允许可证明仅注释/换行的并行编辑，保留字节差异审计，不覆盖用户文件。"""
    drift = []
    for relative, expected in files.items():
        path = ROOT / relative
        current = path.read_bytes()
        actual = hashlib.sha256(current).hexdigest()
        if actual == expected:
            continue
        relative_git = relative.replace("\\", "/")
        result = subprocess.run(["git", "show", ":" + relative_git], cwd=ROOT, capture_output=True, check=False)
        candidates = [result.stdout, result.stdout.replace(b"\r\n", b"\n"),
                      result.stdout.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")]
        original = next((value for value in candidates if hashlib.sha256(value).hexdigest() == expected), None)
        if original is None or ast.dump(ast.parse(original.decode("utf-8-sig"))) != ast.dump(ast.parse(current.decode("utf-8-sig"))):
            raise ValueError("冻结实现存在实质改变：" + relative)
        drift.append({"path":relative,"frozen_sha256":expected,"current_sha256":actual,
                      "classification":"comment_or_line_ending_only","ast_identical":True})
    return drift


from agent.types.eval.continue_memory_pilot import ContinueMemoryPilotConfig
_CONFIG = ContinueMemoryPilotConfig()

def continue_run(args):
    args.output = args.output.resolve()
    store = MemoryEvalStore(args.output / "results.db")
    with store.db() as db:
        run = dict(db.execute("SELECT * FROM eval_runs WHERE run_id=?", (args.run_id,)).fetchone())
        if run["status"] != "partial":
            raise RuntimeError("仅接续首批已结束且为partial的冻结实验，禁止与另一执行进程重叠")
        if db.execute("SELECT COUNT(*) FROM eval_calls WHERE status='running'").fetchone()[0]:
            raise RuntimeError("有未确认终态的调用，禁止重复计费")
        config = json.loads(run["config_json"])
    drift = verify_frozen_code(config["files"])
    if source_fingerprint(args.database) != config["source_sha256"]:
        raise ValueError("原题库七表指纹已改变")
    dataset = json.loads((args.output / "questions.json").read_text(encoding="utf-8"))
    cases = select_pilot_cases(dataset)
    questions = {q["question_id"]: q for q in dataset["questions"]}
    groups = defaultdict(list)
    for case in cases:
        groups[case["raw_hash"]].append(case)
    args.context_tokens = config["context_tokens"]
    stop = threading.Event()
    with store.db() as db:
        changed = db.execute("UPDATE eval_runs SET status='running',stop_reason=NULL WHERE run_id=? AND status='partial'", (args.run_id,)).rowcount
        if not changed:
            raise RuntimeError("另一进程已接续实验")
    journal = {"orchestrator_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "workers": 2, "started_at": time.time(), "frozen_code_unchanged": not bool(drift),
        "semantic_code_unchanged": True, "comment_only_drift": drift,
        "note": "只并行不同raw_hash；每条时间线仍按cp1、cp2、cp3顺序；已有终答不重抽。"}
    (args.output / "continuation.json").write_text(dumps(journal), encoding="utf-8")

    def timeline(items):
        for case in sorted(items, key=lambda item: item["checkpoint_id"]):
            if stop.is_set():
                return
            question = questions[case["question_id"]]
            seed = ensure_seed(store, args.run_id, case, question, args, stop)
            evaluate_coverage(store, case, question, seed, args, stop)
            # 顺序与原入口保持一致，种子不会因并发改变。
            import random
            from golden_eval import digest
            tiers = list(config["tiers"])
            random.Random(int(digest(case["case_id"])[:12], 16)).shuffle(tiers)
            for k in tiers:
                if stop.is_set():
                    return
                run_answer(store, case, question, seed, k, args, stop)
            print(dumps({"event": "case_complete", "case_id": case["case_id"]}), flush=True)

    reason = None
    try:
        # 先续跑两条已完成cp1的短线，其余时间线各自独立。
        ordered = sorted(groups.values(), key=lambda items: (
            0 if items[0]["variant"] == "short" else 1,
            0 if items[0]["scenario_id"] in {"python_env_02", "code_debug_02"} else 1,
            items[0]["scenario_id"]))
        with ThreadPoolExecutor(max_workers=_CONFIG.continue_run_max_workers) as pool:
            futures = [pool.submit(timeline, items) for items in ordered]
            for future in as_completed(futures):
                try:
                    future.result()
                except BaseException as exc:
                    stop.set()
                    reason = redact_error(exc)
                write_report(build_report(store.path, args.run_id), args.output)
        if stop.is_set() and reason is None:
            reason = "额度或限流停止派发；未重试已有主模型请求。"
    finally:
        unchanged = source_fingerprint(args.database) == config["source_sha256"]
        with store.db() as db:
            pending = db.execute("SELECT COUNT(*) FROM eval_tasks WHERE requested_k IS NOT NULL AND status NOT IN ('answered','failed')").fetchone()[0]
            status = "complete" if pending == 0 and unchanged and reason is None else "stopped"
            db.execute("UPDATE eval_runs SET status=?,stop_reason=?,finished_at=? WHERE run_id=?", (status,reason,time.time(),args.run_id))
        report = build_report(store.path, args.run_id)
        report["source_unchanged"] = unchanged
        write_report(report, args.output)
        journal.update(finished_at=time.time(), status=status, stop_reason=reason, pending_answers=pending)
        (args.output / "continuation.json").write_text(dumps(journal), encoding="utf-8")
        print(dumps({"event": "continuation_finished", **journal}), flush=True)


def main():
    from golden_eval import DATABASE
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=DATABASE)
    parser.add_argument("--output", type=Path, default=ROOT / "data/evals/golden-memory-20261016-v1")
    parser.add_argument("--run-id", default="golden-memory-20261016-v1")
    continue_run(parser.parse_args())


if __name__ == "__main__":
    main()
