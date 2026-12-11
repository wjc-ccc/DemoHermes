"""Actual request snapshots stay complete and isolated inside each perception trace."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import pytest

from agent.core.model.request_context import RequestContextRecorder, record_provider_request
from agent.core.storage.sqlite.database import Database, connect
from agent.core.storage.sqlite.perception_trace_store import SqlitePerceptionTraceStore
from agent.core.storage.sqlite.errors import AuditConflictError


def recorder(tmp_path):
    db = Database(tmp_path / 'requests.db')
    conn = connect(db.path)
    conn.executescript(Path('agent/core/storage/sqlite/schema/027_perception_traces.sql').read_text(encoding='utf-8'))
    conn.close()
    store = SqlitePerceptionTraceStore(db)
    return RequestContextRecorder(store), store


def capture(recorder, turn='t1', attempt=1, **options):
    return recorder.capture(turn_id=turn, iteration=2, attempt=attempt, provider='fake', model='m1',
        messages=options.get('messages', [{'role': 'user', 'content': 'request'}]),
        tools=options.get('tools'), options={'max_tokens': 128})


def test_full_text_schemas_and_mutation_isolation_survive_restart(tmp_path):
    rec, store = recorder(tmp_path)
    text = 'HEAD-' + '完整内容🙂\n' * 6000 + '-TAIL'
    messages = [{'role': 'system', 'content': '# Policy'}, {'role': 'user', 'content': text}]
    tools = [{'type': 'function', 'function': {'name': 'read', 'parameters': {'type': 'object'}}}]
    expected = deepcopy(dict(messages=messages, tools=tools, max_tokens=128))
    with capture(rec, messages=messages, tools=tools):
        messages[-1]['content'] = 'changed after capture'
        tools[0]['function']['name'] = 'changed'
    saved = RequestContextRecorder(store).get('t1', 2, 'main', 1)
    assert saved['payload'] == expected
    assert saved['payload']['messages'][-1]['content'].endswith('-TAIL')
    assert saved['status'] == 'succeeded'
    store.put(saved)
    with pytest.raises(AuditConflictError):
        store.put({**saved, 'payload': {'messages': []}})


def test_provider_body_replaces_interface_input_and_failed_attempt_is_preserved(tmp_path):
    rec, _ = recorder(tmp_path)
    body = {'model': 'actual', 'system': 'policy', 'messages': [{'role': 'user', 'content': 'full'}]}
    with pytest.raises(RuntimeError):
        with capture(rec):
            record_provider_request(body, format='anthropic_messages')
            body['system'] = 'later mutation'
            raise RuntimeError('network timeout')
    first = rec.get('t1', 2, 'main', 1)
    assert first['format'] == 'anthropic_messages'
    assert first['payload']['system'] == 'policy'
    assert first['status'] == 'failed' and first['error_text'] == 'network timeout'
    with capture(rec, attempt=2):
        pass
    assert rec.get('t1', 2, 'main', 2)['status'] == 'succeeded'
    assert rec.get('t1', 1, 'main', 1) is None
    assert rec.get('t1', 2, 'main', 3) is None


def test_concurrent_requests_do_not_share_provider_payloads(tmp_path):
    rec, _ = recorder(tmp_path)
    barrier = Barrier(2)
    def run(turn):
        with capture(rec, turn):
            barrier.wait(timeout=5)
            record_provider_request({'messages': [{'role': 'user', 'content': turn}]}, format='openai_chat_completions')
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(run, ['one', 'two']))
    for turn in ['one', 'two']:
        assert rec.get(turn, 2, 'main', 1)['payload']['messages'][0]['content'] == turn


def test_claude_captures_converted_body_without_headers(monkeypatch, tmp_path):
    from agent.core.model.claude import ClaudeModel
    rec, _ = recorder(tmp_path)
    sent = []
    def post(*args, **kwargs):
        sent.append(deepcopy(kwargs['json']))
        return SimpleNamespace(status_code=200, json=lambda: {'content': [{'type': 'text', 'text': 'done'}], 'stop_reason': 'end_turn'})
    monkeypatch.setattr('agent.core.model.claude.httpx.post', post)
    model = ClaudeModel(model_name='test', api_key='secret-not-in-context', base_url='http://unused')
    messages = [{'role': 'system', 'content': 'first'}, {'role': 'system', 'content': 'second'}, {'role': 'user', 'content': 'question'}]
    tools = [{'type': 'function', 'function': {'name': 'read', 'parameters': {'type': 'object'}}}]
    with capture(rec, messages=messages, tools=tools):
        model.chat(messages, tools, max_tokens=128)
    saved = rec.get('t1', 2, 'main', 1)
    assert saved['payload'] == sent[0]
    assert saved['payload']['system'] == 'first\n\nsecond'
    assert saved['payload']['tools'][0]['input_schema'] == {'type': 'object'}
    assert 'secret-not-in-context' not in json.dumps(saved)


def test_loop_captures_each_attempt_after_media_preparation(tmp_path):
    from agent.types.model import ModelResponse
    from tests.agent_fakes import make_agent, run_agent_turn
    from agent.types.conversation import Session, Message
    rec, _ = recorder(tmp_path)
    class Model:
        calls = 0
        def chat(self, messages, tools=None, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError('first failure')
            return ModelResponse(text='done')
    loop = make_agent(model=Model(), model_retries=1)
    loop.request_contexts = rec
    result = run_agent_turn(loop, Session(), Message(content_text='full question'))
    assert result.completed and result.final_text == 'done'
    assert rec.get(result.turn_id, 1, 'main', 1)['error_text'] == 'first failure'
    assert rec.get(result.turn_id, 1, 'main', 2)['payload']['messages'][-1] == {'role': 'user', 'content': 'full question'}


def test_real_runtime_wires_durable_request_capture(tmp_path, monkeypatch):
    from agent.core.runtime import build_runtime
    from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
    from agent.types.channel import InboundEvent, SessionSource
    from agent.types.model import ModelResponse
    from agent.types.runtime import RuntimeConfig
    monkeypatch.setenv('JEVMODEL_API_KEY', '')
    class Model:
        name = 'context-test'
        seen = None
        def chat(self, messages, tools=None, **options):
            self.seen = deepcopy(dict(messages=messages, tools=tools, **options))
            return ModelResponse(text='done')
    model = Model()
    runtime = build_runtime(RuntimeConfig(use_memory=False, use_action=False, data_root=tmp_path),
        model_registry=SimpleNamespace(get=lambda *args: model))
    runtime.start()
    try:
        reply = runtime.gateway.ask(InboundEvent(text='完整输入', source=SessionSource(user_id='context-test')), timeout=10)
        turn = reply.metadata['turn_id']
        assert reply.text == 'done'
        saved = runtime.storage.request_contexts.get(turn, 1, 'main', 1)
        assert saved['payload'] == model.seen
        assert saved['payload']['tools']
    finally:
        runtime.stop()
    restored = RuntimeStorage.open(tmp_path / 'agent.db').request_contexts.get(turn, 1, 'main', 1)
    assert restored == saved
