"""显式执行已授权的记忆重建并核对原始记录；不装配模型或回放历史。"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage


OLD = {"memory_cards", "jobs", "memory_experiences", "memory_terms", "memory_evidence",
       "memory_card_versions", "memory_conflicts", "memory_review_turns", "memory_card_decisions"}


def quoted(name):
    return '"' + name.replace('"', '""') + '"'


def fingerprint(conn, table, columns):
    rows = conn.execute("SELECT " + ",".join(map(quoted, columns)) + " FROM " + quoted(table)).fetchall()
    encoded = sorted(json.dumps(row, ensure_ascii=False, default=lambda value: value.hex()) for row in rows)
    return {"count":len(rows), "sha256":hashlib.sha256("\n".join(encoded).encode()).hexdigest()}


def rebuild(path, report):
    path = Path(path).resolve()
    if not path.is_file():
        raise FileNotFoundError(path)
    with sqlite3.connect(path) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "memory_jobs" in tables:
            raise RuntimeError("已经是最小协议，不再次重建")
        if conn.execute("SELECT 1 FROM jobs WHERE status='running' LIMIT 1").fetchone():
            raise RuntimeError("仍有运行中的旧任务，请先停止后端")
        preserved = tables - OLD - {"schema_migrations", "sqlite_sequence"}
        columns = {name:[r[1] for r in conn.execute("PRAGMA table_info("+quoted(name)+")")] for name in preserved}
        before = {name:fingerprint(conn,name,fields) for name,fields in columns.items()}
        old_cards = conn.execute("SELECT count(*) FROM memory_cards").fetchone()[0]
        old_jobs = conn.execute("SELECT count(*) FROM jobs").fetchone()[0]
    backups = set(path.parent.glob(path.stem+".pre_memory_minimal.*.db"))
    storage = RuntimeStorage.open(path)
    with storage.db.read() as conn:
        after = {name:fingerprint(conn,name,fields) for name,fields in columns.items()}
        actual = {name:[r[1] for r in conn.execute("PRAGMA table_info("+quoted(name)+")")] for name in ("memory_cards","memory_jobs")}
        result = {"database":str(path), "backups":[str(p) for p in set(path.parent.glob(path.stem+".pre_memory_minimal.*.db"))-backups],
            "discarded_cards":old_cards,"discarded_jobs":old_jobs,"preserved_before":before,"preserved_after":after,
            "preserved_identical":before==after,"columns":actual,
            "cards":conn.execute("SELECT count(*) FROM memory_cards").fetchone()[0],
            "jobs":conn.execute("SELECT count(*) FROM memory_jobs").fetchone()[0],
            "pending_historical_turns":conn.execute("SELECT count(*) FROM turns WHERE memory_pending<>0").fetchone()[0],
            "foreign_key_errors":conn.execute("PRAGMA foreign_key_check").fetchall()}
    result["passed"] = result["preserved_identical"] and not result["cards"] and not result["jobs"] and not result["pending_historical_turns"] and not result["foreign_key_errors"] and bool(result["backups"])
    Path(report).write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding="utf-8")
    if not result["passed"]:
        raise RuntimeError("重建核对失败，请保留备份并检查报告")
    return {key:result[key] for key in ("passed","discarded_cards","discarded_jobs","cards","jobs","pending_historical_turns","preserved_identical","backups")}


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database",type=Path,required=True)
    parser.add_argument("--report",type=Path,required=True)
    args=parser.parse_args()
    print(json.dumps(rebuild(args.database,args.report),ensure_ascii=False))
