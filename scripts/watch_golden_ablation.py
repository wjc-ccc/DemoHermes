"""每分钟只检查终态及额度错误；停止后生成报告，不调用模型或读取日志。"""
from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
sys.path.insert(0,str(ROOT/'scripts'))
from golden_eval import EvalStore,DATABASE
from report_golden_ablation import build_report
import json


from agent.types.eval.watch_golden_ablation import WatchGoldenAblationConfig
_CONFIG = WatchGoldenAblationConfig()

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-id',default='golden-ablation-20261015-v3')
    args=parser.parse_args()
    store=EvalStore(DATABASE)
    print('等待当前运行终态；只读短状态，不调用模型。',flush=True)
    while True:
        with store.db() as db:
            run=db.execute('SELECT status FROM eval_runs WHERE run_id=?',(args.run_id,)).fetchone()
            if run is None:
                raise RuntimeError('运行不存在')
            status=run[0]
            if status not in ('running','stop_requested','prepared'):
                break
            errors=[row[0] for row in db.execute("SELECT c.error FROM eval_calls c JOIN eval_tasks t USING(task_id) WHERE t.run_id=? AND c.error IS NOT NULL ORDER BY c.started_at DESC LIMIT 4",(args.run_id,))]
            if status=='running' and any(re.search(r'quota|usage.?limit|plan.{0,40}limit|insufficient|额度|余额|(?:http.|失败 )[234]0[123]|(?:http.|失败 )429',error,re.I) for error in errors):
                db.execute("UPDATE eval_runs SET status='stop_requested',stop_reason='检测到额度或身份错误，停止新增派发' WHERE run_id=? AND status='running'",(args.run_id,))
        time.sleep(_CONFIG.main_poll_interval)
    report=build_report(store,args.run_id)
    path=ROOT/'data/evals'/(args.run_id+'-report.json')
    path.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({'status':report['status'],'coverage':report['coverage'],'report':str(path)},ensure_ascii=False),flush=True)


if __name__=='__main__':
    main()
