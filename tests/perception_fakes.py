"""感知测试从Session和真实Trace读取阶段状态，不在生产结果上恢复旧字段。"""
from copy import deepcopy
from agent.core.perception.perception_trace import PerceptionTrace


def build_context(perception, session, **options):
    if perception._trace is None:
        perception._trace = PerceptionTrace()
    before = dict(session.context_verdicts)
    result = perception.build(session, **options)
    trace = perception._trace.get(result.metrics.trace_id)
    records = trace.builds[-1].records
    return (result, deepcopy(session.context_anchor), dict(session.context_verdicts), records,
            before != session.context_verdicts)
