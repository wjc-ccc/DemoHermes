"""验证复用旧定案时不调用判官、不带入旧答案的读回状态。"""
import json

import pytest

from scripts import run_golden_cached_jev as replay
from tests.test_golden_eval import store_fixture
from agent.types.context import AdmissionVerdict
from agent.types.conversation import Session


def value(mid, action='trim', missed=False):
    return dict(message_id=mid,tool_call_id='call-'+mid,action=action,missed=missed,
        source='judge',score=.3,still_needed=.3,kind='log',reason='cached')


def test_cache_release_is_incremental_and_does_not_reuse_old_pin():
    records = [dict(iteration=1,message_id='one',verdict_json=json.dumps(value('one'))),
        dict(iteration=3,message_id='one',verdict_json=json.dumps(value('one','keep',True))),
        dict(iteration=2,message_id='two',verdict_json=json.dumps(value('two'))),
        dict(iteration=1,message_id='old-generated',verdict_json=json.dumps(value('old-generated')))]
    frames = replay.cache_frames(records,{'one','two'})
    session = Session(session_id='new')
    assert replay.release(session,frames,1)==['one']
    assert set(session.context_verdicts)=={'one'}
    session.context_verdicts['one']=session.context_verdicts['one'].model_copy(update={'action':'keep','missed':True})
    assert replay.release(session,frames,2)==['two']
    assert session.context_verdicts['one'].action=='keep' and session.context_verdicts['one'].missed
    assert replay.release(session,frames,3)==[]


def test_cache_rejects_a_first_verdict_contaminated_by_old_readback():
    with pytest.raises(ValueError,match='旧运行读回'):
        replay.cache_frames([dict(iteration=1,message_id='one',verdict_json=json.dumps(value('one','keep',True)))],{'one'})


def test_judge_has_no_network_path():
    assert replay.NoJudge().judge([])==[]
    with pytest.raises(RuntimeError,match='禁止新增JEV'):
        replay.NoJudge().judge([object()])


def test_actual_replay_build_uses_current_hint_without_judge(tmp_path):
    from tests.core.test_perception_admission import _three_zone_session
    from agent.types.perception.admission import AdmissionPolicy
    from agent.types.perception.anchor import AnchorConfig
    from agent.types.perception.engine import PerceptionConfig
    store = store_fixture(tmp_path)
    session = _three_zone_session()
    message = next(m for m in session.messages if m.role=='tool' and m.tool_call_id=='c_trim')
    verdict = AdmissionVerdict.model_validate(dict(value(message.message_id),tool_call_id='c_trim'))
    builder = replay.ReplayPerception(store,'t',{1:{message.message_id:verdict}},'parent-task',
        context_judge=replay.NoJudge(),admission_policy=AdmissionPolicy(mode='active',max_judged=0),
        config=PerceptionConfig(anchor_config=AnchorConfig(enabled=False)))
    result = builder.build(session,trace_id='t',iteration=1)
    content = next(m['content'] for m in result.messages if m.get('tool_call_id')=='c_trim')
    assert 'memory_read(reference="tool:c_trim")' in content.splitlines()[0]
    assert result.metrics.admission_judged_count==0 and result.metrics.anchor_builder_attempts==0
    with store.db() as db:
        assert db.execute('SELECT count(*) FROM eval_calls').fetchone()[0]==0
        assert db.execute('SELECT count(*) FROM eval_jev_decisions').fetchone()[0]>=1
