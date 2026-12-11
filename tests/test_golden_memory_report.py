"""经验卡实验的报告口径与数据库只读性。"""
import hashlib
import json
import sqlite3

import pytest

from scripts.report_golden_memory import TIERS, build_report, write_report


def make_database(tmp_path, *, variants=("long", "short")):
    path = tmp_path / "results.db"
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE questions(question_id TEXT PRIMARY KEY,question_json TEXT);
        CREATE TABLE eval_runs(run_id TEXT PRIMARY KEY, status TEXT, stop_reason TEXT, config_json TEXT);
        CREATE TABLE eval_tasks(task_id TEXT PRIMARY KEY,run_id TEXT,question_id TEXT,raw_hash TEXT,
            variant TEXT,condition TEXT,status TEXT,answer TEXT,result_json TEXT,error TEXT,
            case_id TEXT,scenario_id TEXT,checkpoint_id TEXT,requested_k INTEGER,actual_k INTEGER,
            input_hash TEXT,cards_json TEXT,candidate_count INTEGER,runtime_path TEXT,feedback_json TEXT);
        CREATE TABLE eval_scores(task_id TEXT,version TEXT,status TEXT,correct INTEGER,
            rule_json TEXT,semantic_json TEXT,PRIMARY KEY(task_id,version));
        CREATE TABLE eval_calls(call_id TEXT PRIMARY KEY,task_id TEXT,purpose TEXT,provider TEXT,model TEXT,
            status TEXT,input_tokens INTEGER,output_tokens INTEGER,error TEXT,started_at REAL,finished_at REAL);
        CREATE TABLE eval_cases(case_id TEXT PRIMARY KEY,question_id TEXT,scenario_id TEXT,variant TEXT,
            raw_hash TEXT,checkpoint_id TEXT,end_seq INTEGER,ranking_json TEXT,coverage_json TEXT,
            seed_path TEXT,status TEXT);
    """)
    db.execute("INSERT INTO questions VALUES('question',?)", (json.dumps({"text":"本次要求是什么？","reference_answer":"保留已证实要求。"}),))
    db.execute("INSERT INTO eval_runs VALUES(?,?,?,?)", (
        "run", "completed", None, json.dumps({"tiers": list(TIERS), "scorer": "frozen-v1"})))
    for index, variant in enumerate(variants):
        case = f"case-{variant}"
        db.execute("INSERT INTO eval_cases VALUES(?,?,?,?,?,?,?,?,?,?,?)", (
            case, "question", "scenario", variant, "raw-"+variant, "cp1", 10, "[]", "{}", "seed.db", "ready"))
        add_task(db, case, variant, None, status="answered", correct=None)
        for k in TIERS:
            add_task(db, case, variant, k)
    db.commit()
    db.close()
    return path


def add_task(db, case, variant, k, *, status="answered", correct=1):
    identity = f"{case}-k{k}" if k is not None else case+"-bootstrap"
    actual = min(k, 2) if k is not None else None
    cards = [{"card_id": f"card-{i}", "score": 1-i/10} for i in range(actual or 0)]
    db.execute("INSERT INTO eval_tasks VALUES(" + ",".join("?" for _ in range(20)) + ")", (
        identity, "run", "question", "raw-"+variant, variant,
        f"k{k}" if k is not None else "bootstrap", status,
        f"answer-{k}", "{}", None, case, "scenario", "cp1", k, actual,
        f"hash-{case}-{k}" if k is not None else None, json.dumps(cards), 2, "runtime.db", "{}"))
    if k is not None:
        db.execute("INSERT INTO eval_scores VALUES(?,?,?,?,?,?)", (
            identity, "frozen-v1", "known" if correct is not None else "unknown", correct,
            "{}", json.dumps({"facts": [{"id": "f1", "status": "present", "quote": "answer"}]})))
        add_call(db, identity, "main", 100+k, 10)
    else:
        add_call(db, identity, "memory_extract", 100, 10)
        add_call(db, identity, "memory_admission", 200, 20)
    return identity


def add_call(db, task, purpose, incoming, outgoing, *, status="completed"):
    identity = task+"-"+purpose
    db.execute("INSERT INTO eval_calls VALUES(?,?,?,?,?,?,?,?,?,?,?)", (
        identity, task, purpose, "test", "fake", status, incoming, outgoing, None, 1.0, 2.0))


def change(path, sql, args=()):
    with sqlite3.connect(path) as db:
        db.execute(sql, args)


def tier(report, k):
    return next(row for row in report["tiers"] if row["requested_k"] == k)


def test_report_has_six_tiers_and_does_not_count_bootstrap_as_answers(tmp_path):
    path = make_database(tmp_path)
    report = build_report(path, "run")
    assert [row["requested_k"] for row in report["tiers"]] == [0, 3, 6, 12, 20, 30]
    assert report["coverage"]["planned"] == 12
    assert report["coverage"]["answer_cases"] == 2
    assert report["coverage"]["questions"] == report["coverage"]["scenarios"] == 1
    assert report["bootstrap"]["tasks"] == 2
    assert report["bootstrap"]["product_usage"]["total_tokens"] == 660
    assert len(report["pairs"]) == 10
    assert not report["audit_warnings"]


def test_failed_and_unknown_answers_stay_in_quality_and_pair_denominators(tmp_path):
    path = make_database(tmp_path)
    change(path, "UPDATE eval_tasks SET status='failed',error='quota',answer=NULL WHERE task_id=?", ("case-long-k3",))
    change(path, "UPDATE eval_scores SET correct=NULL,status='unknown' WHERE task_id=?", ("case-short-k3",))
    report = build_report(path, "run")
    row = tier(report, 3)
    assert row["quality"]["planned"] == row["quality"]["terminal"] == 2
    assert row["quality"]["failed"] == row["quality"]["unknown"] == 1
    assert row["quality"]["conservative_correct_rate"] == 0
    assert row["paired_vs_k0"]["terminal_pairs"] == 2
    assert row["paired_vs_k0"]["pairs_with_failed_task"] == 1
    assert row["paired_vs_k0"]["pairs_with_unknown_score"] == 1
    assert report["failures"] == {"quota": 1}
    assert len(report["review_queue"]) == 2


def test_missing_usage_stays_unknown_and_does_not_remove_quality_pair(tmp_path):
    path = make_database(tmp_path, variants=("long",))
    change(path, "UPDATE eval_calls SET input_tokens=NULL WHERE task_id=?", ("case-long-k3",))
    report = build_report(path, "run")
    row = tier(report, 3)
    assert row["main_usage"]["total_tokens"] is None
    assert row["main_usage"]["known_output_tokens"] == 10
    assert row["main_usage"]["missing_input_usage"] == 1
    assert row["paired_vs_k0"]["terminal_pairs"] == 1
    assert row["paired_vs_k0"]["query_cost"]["measurable_pairs"] == 0
    assert row["paired_vs_k0"]["query_cost"]["missing_usage_pairs"] == 1


def test_actual_k_and_candidate_shortage_are_reported_without_padding(tmp_path):
    report = build_report(make_database(tmp_path), "run")
    row = tier(report, 30)
    assert row["actual_k"]["distribution"] == {"2": 2}
    assert row["actual_k"]["candidate_insufficient"] == 2
    assert row["actual_k"]["median"] == 2
    assert row["actual_k"]["selection_shortfall"] == 0
    assert tier(report, 0)["actual_k"]["candidate_insufficient"] == 0


def test_identical_actual_input_variation_is_separated_from_card_effect(tmp_path):
    path = make_database(tmp_path, variants=("long",))
    change(path, "UPDATE eval_tasks SET input_hash=? WHERE task_id IN (?,?)", (
        "same-actual-input", "case-long-k0", "case-long-k3"))
    change(path, "UPDATE eval_scores SET correct=0 WHERE task_id=?", ("case-long-k3",))
    report = build_report(path, "run")
    same = report["same_inputs"]
    assert same["identical_input_groups"] == 1
    assert same["groups_with_answer_variation"] == same["groups_with_score_variation"] == 1
    assert report["same_input_pair_summary"]["terminal_pairs"] == 1
    assert report["different_input_pair_summary"]["terminal_pairs"] == 4
    assert tier(report, 3)["paired_vs_k0"]["identical_input_pairs"] == 1


def test_frozen_scorer_version_and_long_short_strata_are_respected(tmp_path):
    path = make_database(tmp_path)
    change(path, "INSERT INTO eval_scores VALUES(?,?,?,?,?,?)", (
        "case-long-k0", "later-review", "known", 0, "{}", "{}"))
    change(path, "UPDATE eval_scores SET correct=0 WHERE task_id=? AND version=?", (
        "case-short-k0", "frozen-v1"))
    report = build_report(path, "run")
    long = next(row for row in report["strata"] if row["variant"] == "long" and row["requested_k"] == 0)
    short = next(row for row in report["strata"] if row["variant"] == "short" and row["requested_k"] == 0)
    assert long["quality"]["correct"] == 1
    assert short["quality"]["correct"] == 0
    assert tier(report, 0)["quality"]["correct"] == 1


def test_cost_purposes_separate_evaluation_and_count_feedback_as_product(tmp_path):
    path = make_database(tmp_path, variants=("long",))
    with sqlite3.connect(path) as db:
        add_call(db, "case-long-k3", "memory_jev", 20, 2)
        add_call(db, "case-long-k3", "scoring", 1000, 100)
        add_call(db, "case-long-bootstrap", "coverage", 2000, 200)
    report = build_report(path, "run")
    assert tier(report, 3)["query_product_usage"]["total_tokens"] == 135
    assert report["bootstrap"]["product_usage"]["total_tokens"] == 330
    usages = {(row["stage"], row["purpose"]): row for row in report["usage_by_purpose"]}
    assert usages[("answer", "scoring")]["category"] == "evaluation"
    assert usages[("bootstrap", "coverage")]["category"] == "evaluation"
    assert usages[("answer", "memory_jev")]["category"] == "product"


def test_pending_tasks_do_not_become_failed_or_silent_correctness_results(tmp_path):
    path = make_database(tmp_path, variants=("long",))
    change(path, "UPDATE eval_tasks SET status='pending',answer=NULL,actual_k=NULL,input_hash=NULL WHERE task_id=?", (
        "case-long-k3",))
    change(path, "DELETE FROM eval_calls WHERE task_id=?", ("case-long-k3",))
    report = build_report(path, "run")
    row = tier(report, 3)
    assert row["quality"]["terminal"] == row["quality"]["failed"] == 0
    assert row["quality"]["conservative_correct_rate"] is None
    assert row["paired_vs_k0"]["nonterminal_pairs"] == 1
    assert row["actual_k"]["unknown_actual_k"] == 1
    assert row["main_usage"]["total_tokens"] is None


def test_semantic_coverage_and_feedback_do_not_self_certify_maturity(tmp_path):
    path = make_database(tmp_path)
    coverage = {"version": "memory-coverage-v1", "status":"known", "all_cards": {"facts": [
        {"id": "f1", "status": "present", "quote": "source", "card_id": "c"}]}, "selected": {"3": {}}}
    change(path, "UPDATE eval_cases SET coverage_json=? WHERE case_id=?", (json.dumps(coverage), "case-long"))
    feedback = {"decisions":[{"result_json": {"judgment": {"adopted": "yes", "effect": "helpful"}}}]}
    change(path, "UPDATE eval_tasks SET feedback_json=? WHERE task_id=?", (json.dumps(feedback), "case-long-k3"))
    report = build_report(path, "run")
    assert report["memory_coverage"]["known_cases"] == report["memory_coverage"]["unknown_cases"] == 1
    assert report["feedback"]["effect_labels"] == {"helpful": 1}
    assert report["feedback"]["independent_accuracy"] is None
    assert report["maturity_validation"]["status"] == "unknown"


def test_feedback_uses_real_worker_envelope_without_counting_metadata_keys(tmp_path):
    path=make_database(tmp_path)
    feedback={"processed_jobs":1,"failed_jobs":[],"pending_jobs":[],"decisions":[
        {"id":"actual-decision","result_json":{"judgment":{"adopted":"yes","effect":"unknown"}}}]}
    change(path,"UPDATE eval_tasks SET feedback_json=? WHERE task_id=?",(json.dumps(feedback),"case-long-k3"))
    report=build_report(path,"run")
    assert report["feedback"]["decisions"]==1
    assert report["feedback"]["unknown_judgments"]==0
    assert report["feedback"]["effect_labels"]=={"unknown":1}


def test_report_reads_database_without_changing_it_and_writes_chinese_artifacts(tmp_path):
    path = make_database(tmp_path)
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    report = build_report(path, "run")
    outputs = write_report(report, tmp_path / "output")
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    saved = json.loads((tmp_path / "output" / "report.json").read_text(encoding="utf-8"))
    text = (tmp_path / "output" / "report.md").read_text(encoding="utf-8")
    assert saved["run_id"] == "run"
    assert "实际k中位数" in text and "生命周期成熟度验证：未知" in text
    assert outputs["json"].endswith("report.json")
    assert outputs["markdown"].endswith("report.md")


def test_missing_run_fails_without_creating_or_changing_database(tmp_path):
    path = make_database(tmp_path)
    with pytest.raises(ValueError, match="运行不存在"):
        build_report(path, "missing")
    nonexistent = tmp_path / "missing.db"
    with pytest.raises(sqlite3.OperationalError):
        build_report(nonexistent, "missing")
    assert not nonexistent.exists()
