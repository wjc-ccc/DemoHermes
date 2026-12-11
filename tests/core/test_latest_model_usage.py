from agent.core.perception.perception_trace import PerceptionTrace
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.types.conversation import Message, Session
from agent.types.memory.scope import IdentityScope
from agent.types.memory.source import TurnRecord
from agent.types.model import ModelResponse
from agent.types.perception.result import PerceptionMetrics, PerceptionResult
from tests.agent_fakes import make_agent, run_agent_turn


def test_newest_response_replaces_usage_and_terminal_failure_clears_it():
    class Model:
        response = ModelResponse(text='ok', usage={'input_tokens': 40, 'output_tokens': 2})
        def chat(self, messages, tools=None, **kwargs):
            if self.response is None:
                raise RuntimeError('offline')
            return self.response
    session = Session(last_input_tokens=100)
    model = Model()
    loop = make_agent(model=model, model_retries=0)
    assert run_agent_turn(loop, session, Message(content_text='first')).completed
    assert session.last_input_tokens == 40
    session.last_input_tokens = 100
    model.response = None
    assert not run_agent_turn(loop, session, Message(content_text='second')).completed
    assert session.last_input_tokens is None


def test_last_input_tokens_reloads_from_the_session_column(tmp_path):
    storage = RuntimeStorage.open(tmp_path / 'agent.db')
    scope = IdentityScope(user_id='usage-migration')
    session = storage.sessions.get_or_create('slot', scope=scope)
    session.last_input_tokens = 123
    user = session.add_message(Message(content_text='question'))
    session.add_message(Message(role='assistant', content_text='answer'))
    turn = TurnRecord(turn_id='turn', session_id=session.session_id,
        user_message_id=user.message_id, started_at=1, finished_at=2, status='completed')
    storage.sessions.commit_turn(session, turn, scope=scope)
    assert storage.sessions.get_session(session.session_id).last_input_tokens == 123
    restored = storage.sessions.get_session(session.session_id)
    restored.last_input_tokens = None
    storage.sessions.commit_turn(restored, turn, scope=scope)
    assert storage.sessions.get_session(session.session_id).last_input_tokens is None


def test_readback_quality_counts_immediate_events_once_across_rebuilds():
    trace = PerceptionTrace()
    trace.record(PerceptionResult(messages=[], metrics=PerceptionMetrics(trace_id='turn')), iteration=1)
    trace.record_projection('turn', 1, 2)
    trace.record_readback_miss('turn', 1)
    trace.record(PerceptionResult(messages=[], metrics=PerceptionMetrics(trace_id='turn')), iteration=2)
    assert trace.get('turn').metrics.admission_missed_count == 1
    assert trace.snapshot().readback_miss_rate == 0.5
