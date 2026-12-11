"""检查两条独立历史并行时的检查点顺序与重复执行保护。"""
import json
import hashlib
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest

from scripts import continue_memory_pilot as continuation
from scripts.run_golden_memory import MemoryEvalStore


def test_comment_only_drift_is_audited_but_behavior_change_rejected(tmp_path,monkeypatch):
    path=tmp_path/"source.py"
    original=b"def value():\n    return 1\n"
    expected=hashlib.sha256(original).hexdigest()
    monkeypatch.setattr(continuation,"ROOT",tmp_path)
    monkeypatch.setattr(continuation.subprocess,"run",lambda *_args,**_kwargs:SimpleNamespace(stdout=original))
    path.write_text("# 新增说明\ndef value():\n    return 1\n",encoding="utf-8")
    drift=continuation.verify_frozen_code({"source.py":expected})
    assert len(drift)==1 and drift[0]["ast_identical"]
    path.write_bytes(b"def value():\n    return 2\n")
    with pytest.raises(ValueError,match="实质改变"):
        continuation.verify_frozen_code({"source.py":expected})


def test_continuation_keeps_each_timeline_order_and_never_rebuilds_dataset(tmp_path, monkeypatch):
    store = MemoryEvalStore(tmp_path / "results.db")
    store.initialize()
    config = {"files": {}, "source_sha256": "source", "context_tokens": 400000, "tiers": [0,3,6,12,20,30]}
    with store.db() as db:
        db.execute("INSERT INTO eval_runs VALUES('run','hash',?,'partial',NULL,1,NULL)", (json.dumps(config),))
    cases = [{"case_id":f"{raw}-{cp}","raw_hash":raw,"question_id":"q","checkpoint_id":f"cp{cp}",
              "variant":"short","scenario_id":raw} for raw in ("python_env_02","code_debug_02") for cp in (3,1,2)]
    dataset = {"questions":[{"question_id":"q","text":"按什么要求处理？"}],"cases":cases,"pilot_case_ids":[c["case_id"] for c in cases]}
    (tmp_path / "questions.json").write_text(json.dumps(dataset), encoding="utf-8")
    imports, answers = {}, []
    lock = threading.Lock()
    def ensure(_store,_run,case,*_args):
        with lock:
            imports.setdefault(case["raw_hash"],[]).append(case["checkpoint_id"])
        return Path("frozen.db")
    def answer(_store,case,_question,_seed,k,*_args):
        with lock:
            answers.append((case["case_id"],k))
    monkeypatch.setattr(continuation,"source_fingerprint",lambda _:"source")
    monkeypatch.setattr(continuation,"ensure_seed",ensure)
    monkeypatch.setattr(continuation,"evaluate_coverage",lambda *_:None)
    monkeypatch.setattr(continuation,"run_answer",answer)
    monkeypatch.setattr(continuation,"build_report",lambda *_:{})
    monkeypatch.setattr(continuation,"write_report",lambda *_:None)
    continuation.continue_run(SimpleNamespace(output=tmp_path,database=tmp_path/"source.db",run_id="run"))
    assert all(order==["cp1","cp2","cp3"] for order in imports.values())
    assert len(answers)==36 and len(set(answers))==36
    with pytest.raises(RuntimeError,match="partial"):
        continuation.continue_run(SimpleNamespace(output=tmp_path,database=tmp_path/"source.db",run_id="run"))
