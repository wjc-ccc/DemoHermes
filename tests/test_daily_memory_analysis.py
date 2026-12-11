"""收益按配对案例统计，未知和没有曝光的卡不能计作成功。"""
from scripts.daily_memory_analysis import analyze_results


def test_paired_gains_and_unknown_regressions_keep_failed_cases():
    dataset={"cases":[{"case_id":"a","world":{"project":"项目A"}},{"case_id":"b","world":{"project":"项目B"}}]}
    tasks=[]
    for case,k,correct in (("a",0,False),("a",5,True),("b",0,True),("b",5,None)):
        tasks.append({"suite":"basic","case_id":case,"requested_k":k,"task_id":f"{case}{k}","result":{
            "score":{"complete_correct":correct},"cards":[],"failure_classification":[]}})
    result=analyze_results(dataset,tasks,[])
    group=next(row for row in result["arms"] if row["k"]==5)
    assert (group["paired_gain"],group["paired_regression"])==(1,1)
    assert result["lifecycle_chains"]==[]
    assert result["extraction"]["audited_cases"]==0
