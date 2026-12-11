"""已知ID的确定性读取、定位、权限及读回保护。全部使用离线SQLite。"""
import json
from datetime import datetime, timedelta, timezone

import pytest

from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.core.storage.sqlite.memory_retrieval import MemoryRetriever
from agent.core.storage.sqlite.markdown_documents import MarkdownDocuments
from agent.core.memory.tools import MemoryReadTool, MemorySearchTool
from agent.core.perception.perception_admission import mark_readback_miss
from agent.types.context import AdmissionVerdict
from agent.types.memory.items import UserMemoryItem, content_sha256
from agent.types.memory.scope import IdentityScope
from agent.types.tools import ToolInvocationContext
from scripts.golden_eval import FixtureTool


@pytest.fixture
def records(tmp_path):
    storage = RuntimeStorage.open(tmp_path / 'runtime.db')
    scope = IdentityScope(tenant_id="cli", user_id="known-id-owner")
    session = storage.sessions.get_or_create('known-id-session', scope=scope)
    bodies = {'message:m-user': '截止时间已改为周四18:00', 'message:m-assistant': '收到更正',
        'message:m-tool': '来自工具的原始消息', 'tool:tc-ok': '前置无关\n'*1800+'TARGET-42 raw=12;reported=12\n'+'后置\n'*500,
        'tool:tc-error': '原始失败诊断', 'tool:tc-data': 'count: 42', 'tool:tc-memory': '上一轮搜索回执'}
    with storage.db.write() as conn:
        for i, role in enumerate(('user', 'assistant', 'tool')):
            mid = ('m-user', 'm-assistant', 'm-tool')[i]
            conn.execute('INSERT INTO messages(message_id,session_id,turn_id,seq_id,role,content_text,source_type,created_at) VALUES(?,?,?,?,?,?,?,?)',
                (mid, session.session_id, None, i, role, bodies['message:'+mid], 'user_authored', 1000+i))
        for tid, result_text, error_text, result_json in [
                ('tc-ok', bodies['tool:tc-ok'], None, None),
                ('tc-error', None, bodies['tool:tc-error'], None),
                ('tc-data', None, None, '{"count":42}'),
                ('tc-memory', bodies['tool:tc-memory'], None, None)]:
            if result_text:
                payload = json.loads(result_json) if result_json else {}
                payload["text"] = result_text
                result_json = json.dumps(payload, ensure_ascii=False)
            conn.execute(
                'INSERT INTO tool_calls(tool_call_id,session_id,tool_name,status,created_at,error_text,result_json) '
                'VALUES(?,?,?,?,?,?,?)',
                (tid, session.session_id, 'memory_search' if tid=='tc-memory' else 'bash',
                 'error' if tid=='tc-error' else 'success', 2000, error_text, result_json))
    for cid,status in [("active","active"),("deleted","deleted"),("disabled","disabled")]:
        storage.memory.put(UserMemoryItem(card_id=cid,kind="stable_preference",slot_key="stable_preference:assistant:"+cid,
            scope_key=scope.storage_key,payload=dict(subject="assistant",attribute=cid,content="用户的稳定偏好"),keywords=("稳定偏好",),status=status))
    documents = MarkdownDocuments(tmp_path/'memory', storage.db)
    initial = documents.read(scope)
    documents.replace_user(scope, '# 约定\n使用中文', expected_hash=initial.disk_hash, actor='model', reason='记录用户约定', source_ref='message:m-user')
    snapshot = documents.read(scope).snapshot
    doc_id = storage.documents.register(snapshot)
    bodies['document:'+doc_id] = snapshot.content
    bodies['manual:'+str(documents.read(scope).revision)] = snapshot.content
    return storage, scope, MemoryRetriever(storage.db, document_root=tmp_path/'memory', documents=documents), bodies


def test_every_known_type_searches_by_id_without_id_in_body(records):
    storage, scope, retriever, bodies = records
    for ref in (*bodies, 'card:active'):
        for query in (ref, ref.partition(':')[2]) if not ref.startswith('manual:') else (ref,):
            hits = retriever.search(scope, query)
            assert [hit.reference for hit in hits] == [ref], (query, hits)
            if ref.startswith('card:'):
                assert hits[0].card_id == 'active' and hits[0].revision == 1


def test_known_bare_ids_read_canonical_reference_and_full_unicode_pages(records):
    storage, scope, retriever, bodies = records
    tool = MemoryReadTool(retriever)
    context = ToolInvocationContext(memory_scope=scope)
    for ref, body in bodies.items():
        offset = 0
        parts = []
        while True:
            result = tool.execute({'reference': ref if ref.startswith('manual:') else ref.partition(':')[2],
                'offset': offset, 'limit': 4000}, context=context)
            assert result.ok, result.error
            assert result.readback_reference == ref
            assert result.output['offset'] == offset and result.output['total_chars'] == len(body)
            parts.append(result.output['content'])
            offset = result.output['next_offset']
            if offset is None:
                break
            assert offset == sum(map(len, parts))
        assert ''.join(parts) == body


def test_ids_do_not_escape_scope_or_revive_deleted_expired_cards(records):
    storage, scope, retriever, bodies = records
    other = IdentityScope(user_id='someone-else')
    for ref in (*bodies, 'card:active'):
        assert retriever.read(other, ref) is None
        assert retriever.search(other, ref) == ()
        if not ref.startswith('manual:'):
            assert retriever.read(other, ref.partition(':')[2]) is None
    for ref in ('message:missing', 'tool:missing', 'card:deleted', 'card:deleted'):
        assert retriever.read(scope, ref) is None
        assert retriever.search(scope, ref) == ()


def test_search_offsets_and_query_recover_middle_of_long_raw_record(records):
    storage, scope, retriever, bodies = records
    context = ToolInvocationContext(memory_scope=scope)
    search = MemorySearchTool(retriever).execute({'query':'TARGET-42'}, context=context)
    assert search.ok
    hit = search.output['hits'][0]
    assert hit['read_offset'] > 4000
    assert f"读取偏移：{hit['read_offset']}" in search.text
    page = MemoryReadTool(retriever).execute({'reference':hit['reference'], 'offset':hit['read_offset']}, context=context)
    assert page.ok and 'TARGET-42 raw=12' in page.output['content']
    positioned = MemoryReadTool(retriever).execute({'reference':'tc-ok', 'query':'TARGET-42'}, context=context)
    assert positioned.ok and 'TARGET-42 raw=12' in positioned.output['content']


def test_search_filters_and_ambiguous_bare_id_require_explicit_type(records):
    storage, scope, retriever, bodies = records
    assert retriever.search(scope, 'message:m-user', source='raw') == ()
    with storage.db.write() as conn:
        sid = conn.execute('SELECT session_id FROM sessions LIMIT 1').fetchone()[0]
        conn.execute(
            'INSERT INTO tool_calls(tool_call_id,session_id,tool_name,status,created_at,result_json) VALUES(?,?,?,?,?,?)',
            ('m-user', sid, 'bash', 'success', 1, '{"text":"另一类同ID资料"}'))
    assert {h.reference for h in retriever.search(scope, 'm-user')} == {'message:m-user', 'tool:m-user'}
    with pytest.raises(ValueError, match='多类记录'):
        retriever.read(scope, 'm-user')
    assert retriever.read(scope, 'message:m-user').content == bodies['message:m-user']


@pytest.mark.parametrize('reference', ['tool:tc', 'message:message-result'])
def test_both_message_and_tool_readback_pin_applied_result(reference):
    verdict = AdmissionVerdict(message_id='message-result', tool_call_id='tc', action='trim', source='judge', score=.4, reason='test')
    updated, pinned = mark_readback_miss({'message-result':verdict}, reference, applied_message_ids=('message-result',))
    assert pinned is not None and pinned.action == 'keep' and pinned.missed
    assert updated['message-result'] == pinned


def test_fixture_known_message_search_read_and_path_error_candidates():
    rows = [dict(message_id='u', role='user', content='截止周四18:00', seq=0),
        dict(message_id='a', role='assistant', content='收到', seq=1),
        dict(message_id='r', role='tool', tool_call_id='c', content='head\n'*1800+'TARGET-BATCH raw=12\n'+'tail\n'*100, seq=2)]
    environment = {'files':{'checkpoint-state.md':'草稿v2'}}
    search = FixtureTool('memory_search', rows, environment)
    for query, expected in [('message:u', 'message:u'), ('u', 'message:u'), ('tool:c', 'tool:c'), ('c', 'tool:c'), ('周四', 'message:u')]:
        assert expected in search.execute({'query':query}, context=None).text
    reader = FixtureTool('memory_read', rows, environment)
    assert reader.execute({'reference':'u'}, context=None).readback_reference == 'message:u'
    assert 'TARGET-BATCH' in reader.execute({'reference':'tool:c', 'query':'TARGET-BATCH', 'limit':600}, context=None).text
    assert not reader.execute({'reference':'message:future'}, context=None).ok
    failed = FixtureTool('read_file', rows, environment).execute({'file_path':'evidence/cp2/checkpoint-state.md'}, context=None)
    assert not failed.ok and failed.output['candidate_paths'] == ['checkpoint-state.md']


def test_query_small_budget_keeps_requested_hit(records):
    storage, scope, retriever, bodies = records
    result = MemoryReadTool(retriever).execute({'reference':'tool:tc-ok', 'query':'TARGET-42'},
        context=ToolInvocationContext(memory_scope=scope))
    assert result.ok, result.error
    assert 'TARGET-42' in result.output['content']


def test_known_id_real_loop_receives_database_evidence_before_final_answer(records):
    from agent.types.conversation import Session, Message
    from agent.types.model import ModelResponse, ToolCallRequest
    from tests.agent_fakes import ToolSet
    from tests.agent_fakes import make_agent, run_agent_turn
    storage, scope, retriever, bodies = records
    registry = ToolSet()
    registry.register(MemoryReadTool(retriever))

    class Model:
        calls = 0
        def chat(self, messages, tools=None, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return ModelResponse(tool_calls=[ToolCallRequest(id='known-read', name='memory_read',
                    arguments={'reference':'tc-ok','query':'TARGET-42'})])
            content = next(m['content'] for m in reversed(messages) if m.get('role')=='tool')
            assert 'TARGET-42 raw=12;reported=12' in content
            assert '引用：tool:tc-ok' in content
            return ModelResponse(text='raw=12;reported=12')

    model = Model()
    result = run_agent_turn(make_agent(model=model, tools=registry, max_iterations=2, model_retries=0), 
        Session(session_id='fresh-session'), Message(role='user',content_text='读取tc-ok中的TARGET-42'), memory_scope=scope)
    assert result.completed and result.final_text=='raw=12;reported=12' and model.calls==2


def test_trim_recovery_reference_is_on_first_line():
    from tests.core.test_perception_admission import _build, _three_zone_session, _FakeJudge, _THREE_ZONE_NEEDS, _tool_contents
    result = _build(_three_zone_session(), judge=_FakeJudge(_THREE_ZONE_NEEDS), usage=.75)[0]
    first = _tool_contents(result)['c_trim'].splitlines()[0]
    assert 'memory_read(reference="tool:c_trim")' in first
    assert '不拼接目录' in first
