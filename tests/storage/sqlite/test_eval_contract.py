"""保留正式存储的历史前缀及不可变结果契约。"""
import pytest
from pydantic import ValidationError
from agent.types.eval.datasets import MemoryEvalDataset
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from tests.storage.sqlite.eval_fixtures import _definition

def test_question_reads_only_its_declared_turn_prefix_and_versions_roundtrip(tmp_path):
    definition = MemoryEvalDataset.model_validate(_definition())
    case = definition.cases[0]
    history = case.history_for(case.questions[0])
    assert [turn.turn_id for session in history for turn in session.turns] == ["t1", "t2"]
    store = RuntimeStorage.open(tmp_path / "agent.db").evals
    store.publish(definition)
    assert store.get_dataset("perception_behavior", "1.0.0") == definition
    with store.db.read() as conn:
        assert conn.execute("SELECT question_schema_version,history_end_turn_id FROM eval_questions").fetchone() == ("2", "t2")

def test_question_cannot_reference_later_turn_or_an_unavailable_memory():
    with pytest.raises(ValidationError, match="未来"):
        MemoryEvalDataset.model_validate(_definition(evidence=("t3",)))
    with pytest.raises(ValidationError):
        MemoryEvalDataset.model_validate(_definition(active=("missing",)))

def test_results_are_bound_to_published_question_hash_and_answer_cannot_be_rewritten(tmp_path):
    definition = MemoryEvalDataset.model_validate(_definition())
    store = RuntimeStorage.open(tmp_path / "agent.db").evals
    store.publish(definition)
    store.start_run(run_id="r1", dataset_id=definition.dataset_id, dataset_version=definition.version,
                    provider="fixture", model="fixture-v1", prompt_version="repair-v1", extractor_version="v7")
    store.put_result("r1", "prefix", "q1", status="pending", result={"actual_answer":"七天"})
    store.put_result("r1", "prefix", "q1", status="passed", result={"actual_answer":"七天", "review":"evidence checked"})
    with pytest.raises(ValueError, match="rewritten"):
        store.put_result("r1", "prefix", "q1", status="passed", result={"actual_answer":"三十天"})
    with pytest.raises(ValueError, match="published dataset"):
        store.put_result("r1", "prefix", "missing", status="passed", result={"actual_answer":"七天"})
    record = store.get_run("r1")["results"][0]
    assert record["question_hash"] == definition.cases[0].questions[0].fingerprint()
    assert record["question_schema_version"] == "2"
    assert len(record["result"]["review_history"]) == 1
