"""离线收紧已保存轨迹的独立验收金标，原 oracle 和真实 JEV 结果均保留。"""
from pathlib import Path
import json
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from scripts.daily_memory_lifecycle import oracle_usage,offline_parameter_replay
from scripts.daily_memory_store import DailyStore,dumps,save_json
from scripts.run_daily_memory_eval import safe_name
from scripts.daily_memory_reporting import report


def audit(output):
    definition=json.loads((output/"dataset.json").read_text(encoding="utf-8"))
    cases={case["case_id"]:case for case in definition["cases"]}
    store=DailyStore(output/"results.db")
    with store.db() as db:
        rows=[dict(row) for row in db.execute("SELECT * FROM daily_tasks WHERE suite='lifecycle' AND status IN ('completed','failed')")]
    changed=total=0
    for row in rows:
        result=json.loads(row["result_json"])
        spec=cases[row["case_id"]]
        task_case=spec["task_cases"][row["step"]-1]
        for decision in result.get("card_jev",[]):
            payload=decision["result_json"]
            card=payload.get("context",{}).get("card") or next((card for card in result.get("counts_before",[]) if card["card_id"]==decision["card_id"]),{})
            current=oracle_usage(card,result.get("events",[]),task_case,spec)
            original=decision.setdefault("original_oracle",decision.get("oracle",{}))
            changed+=int(any(original.get(key)!=current.get(key) for key in ("adopted","effect")))
            total+=1
            decision["oracle"]=current
        with store.db() as db:
            db.execute("UPDATE daily_tasks SET result_json=? WHERE task_id=?",(dumps(result),row["task_id"]))
    # 不改实际统计和已选生产参数；另存新金标下的离线重排供比较。
    for spec in cases.values():
        for folder in (output/"lifecycles"/safe_name(spec["case_id"])).glob("*/history.json"):
            history=json.loads(folder.read_text(encoding="utf-8"))
            with store.db() as db:
                tasks=[json.loads(row[0]) for row in db.execute("SELECT result_json FROM daily_tasks WHERE suite='lifecycle' AND case_id=? AND arm=?",(spec["case_id"],folder.parent.name))]
            oracles={decision["id"]:decision["oracle"] for task in tasks for decision in task.get("card_jev",[])}
            for event in history["events"]:
                if event.get("decision_id") in oracles:
                    oracle=oracles[event["decision_id"]]
                    event["oracle_adopted"],event["oracle_effect"]=oracle["adopted"],oracle["effect"]
            save_json(folder.parent/"parameter-replay-oracle-v3.json",offline_parameter_replay(history["events"],history["initial_cards"],history["query_snapshots"]))
    save_json(output/"oracle-audit.json",{"oracle_version":"parameter-oracle-v3","decisions":total,
        "labels_changed":changed,"model_calls":0,"card_counts_changed":False,"production_parameters_changed":False,
        "reason":"多动作或混合经验保留未知，不以整组来源基线为单卡采纳金标"})
    report(output)


if __name__=="__main__":audit(Path(sys.argv[1]))
