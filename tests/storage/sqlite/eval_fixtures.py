"""正式存储迁移测试使用的最小数据，不依赖历史题库。"""

def _definition(evidence=("t1",), active=()):
    return dict(dataset_id="perception_behavior", version="1.0.0", schema_version="2",
                title="时序", description="问题只读取历史前缀", created_at="2026-10-10T09:00:00+08:00",
                cases=[dict(case_id="prefix", title="前缀", scenario="correction", target="perception",
                            difficulty="multi_session", abilities=["temporal"],
                            history=[dict(session_id="s1", occurred_at="2026-10-01T09:00:00+08:00", turns=[
                                dict(turn_id="t1", user_text="保留期七天。"),
                                dict(turn_id="t2", user_text="先检查索引。", tool_results=[dict(
                                    tool_call_id="tool-1", name="read_file", arguments={"path":"index.txt"},
                                    status="error", error="missing index")]),
                                dict(turn_id="t3", user_text="更正为三十天。")])],
                            questions=[dict(question_id="q1", question_schema_version="2",
                                            history_end_turn_id="t2", expected_active_memory_ids=active,
                                            evidence_turn_ids=evidence, text="当前保留几天？",
                                            asked_at="2026-10-02T09:00:00+08:00",
                                            reference_answer="七天，索引检查失败。", required_meaning=["七天"])])])
