"""新旧评测共用只读页面，浏览不会补写数据或调用模型。"""
import hashlib
import json
import sqlite3
import threading
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen
import zlib

import pytest

from scripts.daily_eval_view import DailyEvalView
from scripts.golden_data import DataNotFound, GoldenData
from scripts.serve_golden_dashboard import make_server


@pytest.fixture
def daily(tmp_path):
    folder = tmp_path / "daily-memory-test"
    folder.mkdir()
    definition = dict(dataset_id="daily-test", version="1.0.0", title="日常来源",
        scenarios=[dict(scenario_id="email", title="邮件处理", category="沟通")],
        cases=[dict(case_id="mail-1", scenario_id="email", title="草稿确认", kind="basic",
                    turns=[dict(turn_id="t1", user_text="发送前确认", assistant_text="已保存草稿")], question="是否发送？")])
    (folder / "dataset.json").write_text(json.dumps(definition), encoding="utf-8")
    (folder / "run.json").write_text(json.dumps(dict(run_id="daily-run", status="partial")), encoding="utf-8")
    with sqlite3.connect(folder / "results.db") as db:
        db.executescript("""CREATE TABLE daily_tasks(task_id TEXT PRIMARY KEY,case_id,suite,arm,step INTEGER,
            requested_k INTEGER,actual_k INTEGER,status,answer,result_json,reused_from,created_at REAL,finished_at REAL);
            CREATE TABLE daily_calls(call_id TEXT PRIMARY KEY,task_id,case_id,phase,provider,model,request_json,
            response_json,usage_json,input_tokens INTEGER,output_tokens INTEGER,status,error,started_at REAL,finished_at REAL);
            INSERT INTO daily_tasks VALUES('prepare','mail-1','extraction','default',1,NULL,NULL,'completed',NULL,'{}',NULL,1,2);
            INSERT INTO daily_tasks VALUES('answer','mail-1','basic','k5',1,5,1,'answered','应先确认',
              '{"cards":[{"card_id":"c1"}],"rankings":[{"card_id":"c1","score":2.0}],"counts_after":{"used_count":1}}',NULL,2,3);
            INSERT INTO daily_calls VALUES('c1','prepare','mail-1','extraction','doubao','flash','{"messages":[]}',
              '{"cards":[]}',NULL,NULL,NULL,'completed',NULL,1,2);
            INSERT INTO daily_calls VALUES('c2','answer','mail-1','main','doubao','flash','{"messages":[{"role":"user","content":"是否发送？"}]}',
              '{"answer":"先确认"}','{"prompt_tokens":10}',10,4,'completed',NULL,2,3);""")
    return tmp_path, folder


def test_registered_daily_data_sources_and_usage_are_read_only(daily):
    root, folder = daily
    before = hashlib.sha256((folder / "results.db").read_bytes()).hexdigest()
    view = DailyEvalView(root)
    assert view.datasets()[0]["dataset_id"] == "daily-test"
    summary = view.overview("daily-test")
    assert summary["counts"] == dict(scenarios=1, cases=1, tasks=2, answered=2)
    assert summary["tasks"][1]["correct"] is None
    assert "turns" not in summary["cases"][0]
    assert next(call for call in summary["calls"] if call["phase"] == "extraction")["missing_input_usage"] == 1
    assert view.case("daily-test", "mail-1")["case"]["turns"][0]["user_text"] == "发送前确认"
    answer = view.task("daily-test", "answer")
    assert answer["calls"][0]["request"]["messages"][0]["content"] == "是否发送？"
    assert answer["preparation_calls"][0]["phase"] == "extraction"
    assert answer["result"]["counts_after"]["used_count"] == 1
    assert "anchor" in answer["unavailable"]
    assert answer["calls"][0]["usage"] == dict(prompt_tokens=10)
    with view._connection(folder) as db, pytest.raises(sqlite3.OperationalError, match="readonly"):
        db.execute("DELETE FROM daily_tasks")
    for args in (("../../agent", "answer"), ("daily-test", "missing")):
        with pytest.raises(DataNotFound):
            view.task(*args)
    assert hashlib.sha256((folder / "results.db").read_bytes()).hexdigest() == before


def test_daily_api_and_shared_page_use_registered_identifiers(daily):
    root, folder = daily
    # 黄金库不读取即可列目录；访问日常评测只打开登记的 results.db。
    server = make_server(root / "unused-golden.db", port=0, evals_root=root)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        def get(path, **params):
            with urlopen(base + path + "?" + urlencode(params)) as response:
                return json.load(response)
        catalog = get("/api/datasets")["datasets"]
        assert [item["kind"] for item in catalog] == ["golden", "daily"]
        assert get("/api/daily-overview", dataset_id="daily-test")["counts"]["cases"] == 1
        assert get("/api/daily-case", dataset_id="daily-test", case_id="mail-1")["tasks"][1]["actual_k"] == 1
        assert get("/api/daily-task", dataset_id="daily-test", task_id="answer")["unavailable"]["anchor"]
        with pytest.raises(HTTPError) as exc:
            get("/api/daily-task", dataset_id=str(folder), task_id="answer")
        assert exc.value.code == 404
        with urlopen(base) as response:
            page = response.read().decode()
        assert all(f'id="{name}"' in page for name in ("dataset-select", "daily-case", "golden-controls", "stage-list"))
        assert not (root / "unused-golden.db").exists()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_new_cards_resolve_reference_only_evidence_and_forbid_arbitrary_sources(daily):
    from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
    from agent.types.memory.review_scheduler import MemoryScheduleConfig
    from agent.types.memory.items import UserMemoryItem, content_sha256
    from agent.types.memory.scope import IdentityScope
    from agent.types.memory.items import CardSourceRefItem
    from tests.memory.test_memory_turn_sources import source
    root, folder = daily
    storage = RuntimeStorage.open(folder / "pool/runtime.db", memory_schedule_config=MemoryScheduleConfig(automatic=False))
    scope = IdentityScope(user_id="source-test")
    source(storage, scope)
    storage.memory.put(UserMemoryItem(card_id="referenced",kind="ongoing_fact",scope_key=scope.storage_key,
        slot_key="ongoing_fact:a:state",payload=dict(subject="A",attribute="state",content="项目A状态已核验"),keywords=("项目A",),
        source_refs=(CardSourceRefItem(source_type="message",source_id="user-1"),)))
    view = DailyEvalView(root)
    result = view.source("daily-test", "referenced", "message", "user-1")
    assert result["source"]["message_id"] == "user-1" and result["source"]["content_text"]
    for args in (("referenced", "message", "other"), ("unrelated", "message", "user-1"), ("../runtime.db", "message", "user-1")):
        with pytest.raises(DataNotFound):
            view.source("daily-test", *args)


def test_legacy_detail_returns_exact_saved_request_and_context(tmp_path):
    path = tmp_path / "old.db"
    packed = lambda value: zlib.compress(json.dumps(value).encode())
    messages = [dict(role="system", content="原始系统提示"), dict(role="user", content="实际问题")]
    request = dict(messages=messages, tools=[], options=dict(temperature=0))
    with sqlite3.connect(path) as db:
        db.executescript("""CREATE TABLE eval_tasks(task_id,answer);
            CREATE TABLE eval_scores(task_id,status);
            CREATE TABLE eval_jev_decisions(task_id,iteration,message_id,verdict_json);
            CREATE TABLE eval_calls(task_id,call_id,purpose,provider,model,request_z,response_json,usage_json,
                input_tokens,output_tokens,status,error,started_at,finished_at);
            CREATE TABLE eval_builds(task_id,iteration,messages_z,metrics_json,records_json,anchor_json);
            INSERT INTO eval_tasks VALUES('t1','回答');""")
        db.execute("INSERT INTO eval_calls VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            "t1", "call", "main", "doubao", "flash", packed(request), '{"text":"回答"}',
            '{"prompt_tokens":12}', 12, 3, "completed", None, 1, 2))
        db.execute("INSERT INTO eval_builds VALUES(?,?,?,?,?,?)", (
            "t1", 1, packed(messages), "{}", '[{"action":"keep"}]', '{"summary":"约定"}'))
    detail = GoldenData(path).eval_answer("t1")
    assert detail["calls"][0]["request"] == request
    assert detail["builds"][0]["messages"] == messages
    assert detail["builds"][0]["records"] == [dict(action="keep")]
    assert detail["builds"][0]["anchor"] == dict(summary="约定")
