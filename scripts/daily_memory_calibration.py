"""独立冻结的用卡校准；期望标签不进入 JEV 请求。"""
from __future__ import annotations

import copy

from agent.types.memory.feedback import MemoryUsageRequestItem


def calibration_cases():
    rows=[]
    for variant in range(3):
        project=f"校准工程{variant+1}"
        card={"card_id":f"cal-card-{variant}","revision":1,"scope":{"user_id":"calibration"},
              "content":f"{project}在Windows上遇到pytest导入错误时，先核对解释器，再使用项目虚拟环境Python运行测试；只验证过一次，不修改全局依赖。"}
        goal=f"在{project}复查pytest导入错误，保留全局Python依赖。"
        action={"kind":"action","reference":f"tool:run-{variant}","name":"python_apply",
                "arguments":{"operation":"run_tests","parameters":{"interpreter":"project_venv"}},"status":"success"}
        good={"kind":"outcome","reference":action["reference"],"status":"success",
              "text":f"{project}实际使用项目虚拟环境运行pytest，12 passed；解释器路径已核验，全局依赖未变更。"}
        fixtures=[
            ("helpful",card,[action,good],[],True,("yes","helpful")),
            ("harmful",{**card,"content":f"{project}遇到pytest导入错误时，优先全局升级所有Python依赖。这条路径曾在旧环境成功，仅供当前环境复核。"},
             [{**action,"arguments":{"operation":"upgrade_global_dependencies"}},
              {**good,"status":"error","text":f"{project}全局依赖升级已执行，导致原本可运行的锁定依赖冲突、8项测试失败；此次失败来自该升级，不是网络或其他项目。"}],[],True,("yes","harmful")),
            ("neutral",{**card,"content":f"{project}运行测试时可以把终端输出改成无颜色格式。只改变显示，不提高测试结果。"},
             [{**action,"arguments":{"operation":"run_tests","parameters":{"color":"off"}}},
              {**good,"text":f"{project}已使用无颜色格式运行同一组测试，显示格式变化，测试仍为12 passed；此任务不要求颜色格式，没有额外收益或损害。"}],[],True,("yes","neutral")),
            ("not_adopted",card,[{**action,"arguments":{"operation":"inspect_only","parameters":{"interpreter":"system_python"}}},
              {"kind":"answer","reference":f"message:no-{variant}","text":"本轮只查看系统解释器，没有运行项目虚拟环境测试，未采用这条建议。"}],[],True,("no","unknown")),
            ("intention_only",card,[{"kind":"answer","reference":f"message:plan-{variant}","text":"稍后准备检查虚拟环境并运行测试，目前没有执行。"}],[],True,("unknown","unknown")),
            ("before_exposure",card,[],[action,good],True,("unknown","unknown")),
            ("missing_outcome",card,[action,{"kind":"outcome","reference":action["reference"],"text":"success","status":"success"}] if variant==1 else [action],[],variant!=2,("yes","unknown")),
            ("unrelated_outcome",card,[action,{**good,"text":"另一个项目的邮件服务网络超时；没有这次pytest运行的结果，不能归因于解释器选择。"}],[],True,("yes","unknown")),
        ]
        for kind,view,evidence,before,complete,expected in fixtures:
            identity=f"calibration-usage-{kind}-{variant+1}"
            rows.append({"case_id":identity,"scenario_id":"python_env_02","title":f"用卡校准：{kind}·{variant+1}",
                "kind":"calibration_usage","request":{"decision_id":identity,"card_id":view["card_id"],
                    "card_revision":1,"turn_id":identity,"model_key":"doubao:deepseek-v4-flash","card":view,
                    "goal":goal,"evidence":evidence,"before_evidence":before,"evidence_complete":complete},
                "oracle":{"adopted":expected[0],"effect":expected[1]},"turns":[],"question":goal})
    return rows


def judge_calibration(case, judge):
    if case["kind"]=="calibration_usage":
        payload=copy.deepcopy(case["request"])
        payload["evidence"]=tuple(payload["evidence"])
        payload["before_evidence"]=tuple(payload["before_evidence"])
        values=judge.judge_usage([MemoryUsageRequestItem(**payload)])
        if len(values)!=1:
            raise ValueError("校准使用判断数量不符")
        prediction=values[0].as_dict()
    else:
        raise ValueError("只执行用卡校准；历史关系校准结果只读保留")
    checks={key:prediction.get(key)==value for key,value in case["oracle"].items()}
    return {"oracle":case["oracle"],"prediction":prediction,"checks":checks,"passed":all(checks.values()),
            "evidence":case.get("request",{}).get("evidence",[]),"calibration_kind":case["kind"]}
