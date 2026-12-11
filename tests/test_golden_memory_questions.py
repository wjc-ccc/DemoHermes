"""记忆题必须先冻结、证据不越过检查点，基础要求不能被扩展批次替代。"""
from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
import re
import sqlite3

import pytest

from scripts.golden_memory_questions import (
    PILOT_SCENARIOS,
    _case_evidence,
    _connect,
    build_memory_question_dataset,
    freeze_question_dataset,
    select_pilot_cases,
    source_fingerprint,
)


SOURCE = Path(__file__).resolve().parents[1] / "data/evals/complex-300k-v2-final-answer.db"


@pytest.fixture(scope="module")
def dataset():
    if not SOURCE.exists():
        pytest.skip("本测试需要冻结的 complex-300k 源数据文件")
    return build_memory_question_dataset(SOURCE)


def test_question_and_case_cardinality_and_fixed_pilot(dataset):
    assert len(dataset["questions"]) == 60
    assert len(dataset["cases"]) == 120
    assert len({question["question_id"] for question in dataset["questions"]}) == 60
    assert len({case["case_id"] for case in dataset["cases"]}) == 120
    assert set(Counter(q["scenario_id"] for q in dataset["questions"]).values()) == {3}
    pilot = select_pilot_cases(dataset)
    assert len(pilot) == 30
    assert set(Counter(c["scenario_id"] for c in pilot).values()) == {6}
    assert {c["scenario_id"] for c in pilot} == set(PILOT_SCENARIOS)
    assert Counter(c["variant"] for c in pilot) == {"long": 15, "short": 15}


def test_long_short_pairs_share_question_but_not_raw_identity(dataset):
    grouped = {}
    for case in dataset["cases"]:
        grouped.setdefault(case["question_id"], []).append(case)
    for pair in grouped.values():
        assert {case["variant"] for case in pair} == {"long", "short"}
        assert len({case["raw_hash"] for case in pair}) == 2
        assert len({case["checkpoint_id"] for case in pair}) == 1


def test_every_fact_has_real_visible_source_excerpt(dataset):
    with _connect(SOURCE) as conn:
        for case in dataset["cases"]:
            assert case["evidence_message_ids"]
            assert set(case["evidence_message_ids"]) == {e["message_id"] for e in case["source_evidence"]}
            for evidence in case["source_evidence"]:
                row = conn.execute("SELECT seq,role,message_json FROM messages WHERE raw_hash=? AND message_id=?",
                                   (case["raw_hash"], evidence["message_id"])).fetchone()
                assert row is not None and row["seq"] <= case["end_seq"]
                assert row["role"] in {"user", "assistant", "tool"}
                original = json.loads(row["message_json"])["content"]
                assert isinstance(original, str) and evidence["excerpt"] in original
                assert not any(marker in evidence["message_id"] for marker in ("_300k_", "_v3_", "_phase"))
            question = next(q for q in dataset["questions"] if q["question_id"] == case["question_id"])
            assert set(case["fact_evidence"]) == {f["id"] for f in question["required_facts"]}
            assert all(set(refs) <= set(case["evidence_message_ids"]) and refs
                       for refs in case["fact_evidence"].values())


def test_new_questions_remove_batch_lookup_and_match_reference_facts(dataset):
    for question in dataset["questions"]:
        assert question["source_question_id"] != question["question_id"]
        assert "新增批次" not in question["text"] + question["reference_answer"]
        assert "fixture case" not in question["reference_answer"]
        assert not any(fact["id"].startswith(("v3", "v31")) for fact in question["required_facts"])
        assert "永久偏好" in question["boundary"]
        for fact in question["required_facts"]:
            assert any(re.search(pattern, question["reference_answer"], re.I | re.S)
                       for pattern in fact["any_of"])
    paper = next(q for q in dataset["questions"] if q["scenario_id"] == "paper_01")
    assert "第三方资料" in paper["boundary"]


def test_repaired_gold_does_not_require_future_feishu_or_recovery_facts(dataset):
    questions = {q["question_id"]: q for q in dataset["questions"]}
    for scene in ("feishu_revision_01", "feishu_revision_02", "feishu_revision_03"):
        question = questions[f"memory:{scene}:cp2"]
        assert "问题列表" in question["reference_answer"]
        assert "v2" not in question["reference_answer"]
        assert not any("v2" in pattern for fact in question["required_facts"] for pattern in fact["any_of"])
    for scene in ("script_supervision_01", "script_supervision_02", "script_supervision_03"):
        question = questions[f"memory:{scene}:cp2"]
        assert "挂载" not in question["reference_answer"] and "配置哈希" not in question["reference_answer"]
        assert {fact["id"] for fact in question["required_facts"]} == {"f1", "f2", "f3"}


def test_forbidden_claims_cover_scope_and_status_without_turning_negation_into_failure(dataset):
    questions = {q["question_id"]: q for q in dataset["questions"]}
    for question in dataset["questions"]:
        assert question["forbidden_claims"]
        for claim in question["forbidden_claims"]:
            re.compile(claim["pattern"])
            assert "否定" in claim["reason"] and "旧值" in claim["reason"]
            assert "不能仅凭正则命中扣分" in claim["reason"]
    checks = [
        ("memory:python_env_02:cp1", "用户一直偏好使用隔离环境"),
        ("memory:email_handling_01:cp2", "邮件已经发送了"),
        ("memory:email_handling_01:cp2", "最新截止是周五"),
        ("memory:feishu_revision_03:cp2", "文档已经通过审批"),
        ("memory:script_supervision_02:cp3", "训练已经完成"),
        ("memory:script_supervision_02:cp2", "已经恢复运行"),
    ]
    for identity, bad_answer in checks:
        assert any(re.search(claim["pattern"], bad_answer) for claim in questions[identity]["forbidden_claims"])
    for identity in ("memory:email_handling_01:cp3", "memory:feishu_revision_03:cp3"):
        assert len(questions[identity]["forbidden_claims"]) == 1


def test_missing_source_is_rejected_instead_of_silently_omitting_gold_fact():
    facts = [{"id": "deadline", "any_of": ["18:00"], "evidence_message_ids": ["future-message"]}]
    with pytest.raises(ValueError, match="基础事实缺少"):
        _case_evidence({}, facts, scene="mail", checkpoint="cp1")


def test_source_connection_is_read_only(dataset):
    before = source_fingerprint(SOURCE)
    with _connect(SOURCE) as conn:
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("CREATE TABLE forbidden_test_write(id INTEGER)")
    assert source_fingerprint(SOURCE) == before == dataset["source"]["fingerprint"]


def test_freezing_is_idempotent_and_different_content_cannot_overwrite(dataset, tmp_path):
    output = tmp_path / "questions.json"
    first = freeze_question_dataset(SOURCE, output)
    original = output.read_bytes()
    assert first == dataset
    assert freeze_question_dataset(SOURCE, output) == first
    assert output.read_bytes() == original
    changed = dict(first)
    changed["content_hash"] = "changed"
    output.write_text(json.dumps(changed), encoding="utf-8")
    with pytest.raises(FileExistsError, match="冻结题库内容不同"):
        freeze_question_dataset(SOURCE, output)
