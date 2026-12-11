"""Full prompt evidence remains lazy, exact and protected by debug/token access."""
from contextlib import contextmanager
from http.client import HTTPConnection
import json
import threading
from types import SimpleNamespace

from agent.core.gateway.http_api import FrontierHttpServer
from agent.core.model.request_context import RequestContextRecorder


@contextmanager
def serve(*, enabled=True):
    recorder = RequestContextRecorder()
    with recorder.capture(turn_id='t1', iteration=2,
            attempt=1, provider='fake', model='m1', messages=[], tools=None, options={}):
        pass
    gateway = SimpleNamespace(agent_id="main")
    server = FrontierHttpServer(gateway, port=0, request_contexts=recorder, enable_memory_debug=enabled, api_token='secret', allowed_origins=('http://localhost:5173',))
    thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
    def get(path, *, token=True, origin=None):
        conn = HTTPConnection('127.0.0.1', server.server_port, timeout=5)
        headers = {'Authorization': 'Bearer secret'} if token else {}
        if origin: headers['Origin'] = origin
        try:
            conn.request('GET', path, headers=headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally: conn.close()
    try: yield recorder, get
    finally: server.shutdown(); server.server_close(); thread.join(timeout=5)


def test_context_endpoint_exact_selection_and_missing_history():
    with serve() as (recorder, get):
        with recorder.capture(turn_id='t1', iteration=2, attempt=2, provider='fake', model='m1',
                messages=[{'role': 'user', 'content': 'HEAD-' + 'whole\n' * 5000 + '-TAIL'}], tools=None, options={}):
            pass
        path = '/api/debug/traces/perception/context?turn_id=t1&iteration=2&attempt=2&purpose=main'
        status, body = get(path)
        assert status == 200 and body['available']
        assert body['context']['payload']['messages'][0]['content'].endswith('-TAIL')
        assert get(path.replace('attempt=2', 'attempt=1'))[1]['context']['payload']['messages'] == []
        status, missing = get(path.replace('turn_id=t1', 'turn_id=other'))
        assert status == 200 and not missing['available'] and missing['context'] is None
        assert missing['unavailable_reason'] == 'request_context_not_saved'
        assert get(path.replace('iteration=2', 'iteration=0'))[0] == 400
        assert get(path.replace('purpose=main', 'purpose=anchor'))[0] == 400
        assert get(path, token=False)[0] == 401
        assert get(path, origin='https://untrusted.invalid')[0] == 403


def test_context_endpoint_obeys_debug_switch():
    with serve(enabled=False) as (_, get):
        assert get('/api/debug/traces/perception/context?turn_id=t1&iteration=2&attempt=1')[0] == 404
