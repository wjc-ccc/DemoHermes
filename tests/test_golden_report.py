"""核对实际用量和按场景配对统计的关键口径。"""
from scripts.report_golden_ablation import cluster_interval,incoming,usage


def test_entire_turn_cost_excludes_grading_and_preserves_unknown():
    calls=[dict(purpose='main',input_tokens=100,output_tokens=10),
           dict(purpose='main',input_tokens=50,output_tokens=5),
           dict(purpose='jev',input_tokens=20,output_tokens=2),
           dict(purpose='grade',input_tokens=1000,output_tokens=100)]
    assert incoming(calls)==150
    assert usage(calls,{'main','jev','anchor','jev_cache'})==187
    calls[1]['input_tokens']=None
    assert incoming(calls) is None
    assert usage(calls,{'main','jev'}) is None


def test_quality_interval_clusters_scenes_and_keeps_unknown_as_not_correct():
    pairs=[dict(scenario_id=str(i),raw_correct=1,compressed_correct=None) for i in range(5)]
    report=cluster_interval(pairs)
    assert report['interval']==[-1,-1]
    assert report['status']!='支持下降不超过2个百分点'
    assert cluster_interval(pairs[:4])['interval'] is None
