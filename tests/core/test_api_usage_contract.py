"""Provider usage survives the loop, persistence and debug contracts unchanged."""
from agent.core.perception.perception_trace import PerceptionTrace
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.core.storage.sqlite.markdown_documents import MarkdownDocuments
from agent.types.conversation import Message
from agent.types.memory.scope import IdentityScope
from agent.types.memory.source import TurnRecord
from agent.types.model import ModelResponse
from tests.agent_fakes import make_agent, run_agent_turn


def test_raw_cache_details_survive_main_response_and_session_restart(tmp_path):
    usage = {"prompt_tokens": 137, "completion_tokens": 9, "total_tokens": 146,
             "prompt_tokens_details": {"cached_tokens": 100},
             "completion_tokens_details": {"reasoning_tokens": 4},
             "prompt_cache_hit_tokens": 100, "prompt_cache_miss_tokens": 37}
    class Model:
        def chat(self, messages, tools=None, **options):
            return ModelResponse(text="done", usage=usage)
    storage = RuntimeStorage.open(tmp_path / "usage.db")
    scope = IdentityScope(user_id="usage-owner")
    session = storage.sessions.get_or_create("usage", scope=scope)
    trace = PerceptionTrace()
    user = Message(role="user", content_text="hello")
    result = run_agent_turn(make_agent(model=Model(), perception_trace=trace), session, user)
    captured = trace.get(result.turn_id)
    call = captured.builds[0].model_calls[0]
    assert (call.input_token_count, call.output_token_count, call.cached_input_tokens) == (137, 9, 100)
    assert session.last_input_tokens == 137
    turn = TurnRecord(turn_id=result.turn_id, session_id=session.session_id,
                      user_message_id=user.message_id, started_at=1, finished_at=2, status="completed",
                      input_token_count=captured.input_token_count, output_token_count=captured.output_token_count)
    storage.sessions.commit_turn(session, turn, scope=scope, perception=captured)
    reopened = RuntimeStorage.open(storage.db.path)
    restored = reopened.sessions.get_session(session.session_id)
    assert restored.last_input_tokens == 137
    stored = reopened.executions.get_turn(result.turn_id)["perception_trace"]["builds"][0]["calls"][0]
    assert (stored["input_token_count"], stored["output_token_count"], stored["cached_input_tokens"]) == (137, 9, 100)
    assert "usage" not in stored


def test_long_document_has_no_estimated_token_field_or_local_token_limit(tmp_path):
    storage = RuntimeStorage.open(tmp_path / "documents.db")
    documents = MarkdownDocuments(tmp_path / "memory", storage.db)
    scope = IdentityScope(user_id="document-owner")
    before = documents.read(scope)
    text = "完整手册🙂\n" * 10000
    snapshot = documents.replace_user(scope, text, expected_hash=before.disk_hash, actor="human", reason="long manual")
    assert snapshot.content == text and "token_count" not in snapshot.model_dump()
    storage.documents.register(snapshot)
    with storage.db.read() as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(memory_documents)")}
    assert "token_count" not in columns
