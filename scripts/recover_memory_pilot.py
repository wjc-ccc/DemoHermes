"""重放已付费提取响应并修复确定的JSON外壳，不重抽已完成的回答。"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys
import time

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
sys.path.insert(0,str(ROOT/"scripts"))


def _apostrophe_escape(text):
    """只移除JSON双引号字符串内非法的单引号转义，其余转义逐字保留。"""
    result=[]
    in_string=False
    index=0
    while index<len(text):
        char=text[index]
        if char=='"':
            in_string=not in_string
        if in_string and char=="\\" and index+1<len(text):
            following=text[index+1]
            result.extend([following] if following=="'" else [char,following])
            index+=2
            continue
        result.append(char)
        index+=1
    return "".join(result)


def _unique_pairs(pairs):
    result={}
    for key,value in pairs:
        if key in result:
            raise ValueError("恢复对象包含重复字段")
        result[key]=value
    return result


def normalize_extraction_json(text):
    """从单一完整结果提取cards/skipped，保持字段及引用语义。"""
    decoder=json.JSONDecoder(object_pairs_hook=_unique_pairs)
    candidates=[]
    index=0
    while index<len(text):
        position=text.find("{",index)
        if position<0:
            break
        tail=_apostrophe_escape(text[position:])
        try:
            body,end=decoder.raw_decode(tail)
        except (ValueError,TypeError):
            index=position+1
            continue
        if isinstance(body,dict) and set(body)=={"cards","skipped"} and all(isinstance(body[k],list) for k in body):
            candidates.append(body)
            # 原文与规范文本只可能因非法单引号转义而减少少量字符。
            index=position+end
        else:
            index=position+1
    if len(candidates)!=1:
        raise ValueError("没有唯一、完整的cards/skipped JSON，不能猜测修复")
    return json.dumps(candidates[0],ensure_ascii=False)


def _original_parseable(text):
    value=text.strip()
    if value.startswith("```json\n") and value.endswith("```"):
        value=value[8:-3].strip()
    elif value.startswith("```\n") and value.endswith("```"):
        value=value[4:-3].strip()
    try:
        body=json.loads(value)
        return isinstance(body,dict) and set(body)=={"cards","skipped"} and all(isinstance(body[k],list) for k in body)
    except ValueError:
        return False


def recover(args):
    import run_golden_memory as runner
    from continue_memory_pilot import continue_run,verify_frozen_code
    from golden_eval import dumps,digest,pack
    from agent.types.model import ModelResponse
    from agent.core.model.call_options import structured_call_options
    args.output=args.output.resolve()
    store=runner.MemoryEvalStore(args.output/"results.db")
    with store.db() as db:
        run=dict(db.execute("SELECT * FROM eval_runs WHERE run_id=?",(args.run_id,)).fetchone())
        if run["status"]!="stopped" or db.execute("SELECT COUNT(*) FROM eval_calls WHERE status='running'").fetchone()[0]:
            raise ValueError("仅恢复已停止、无未确认HTTP调用的实验")
        config=json.loads(run["config_json"])
        failed=[dict(row) for row in db.execute("SELECT * FROM eval_tasks WHERE condition='bootstrap' AND status='failed'")]
    verify_frozen_code(config["files"])
    if runner.source_fingerprint(args.database)!=config["source_sha256"]:
        raise ValueError("原始题库变化，不能重放")
    recovery_dir=args.output/"recovery"
    recovery_dir.mkdir(exist_ok=True)
    runner.backup_database(store.path,recovery_dir/"results-before.db")
    journal={"started_at":time.time(),"recovery_sha256":hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "normalizer":"single-json-wrapper-and-apostrophe-v1","original_stop_reason":run["stop_reason"],
        "failed_bootstrap_tasks":failed,"new_primary_answers_retried":0,
        "note":"已付费且请求完全相同的提取响应重放为cached/0新增tokens；仅未派发部分或原有限修复调用走网络。"}
    (recovery_dir/"journal.json").write_text(dumps(journal),encoding="utf-8")
    base_model=runner.AuditedModel

    class ReplayModel(base_model):
        def chat(self,messages,tools=None,**options):
            if self.purpose!="memory_extract":
                return super().chat(messages,tools=tools,**options)
            if self.stop.is_set():
                raise RuntimeError("evaluation_stopped")
            options.setdefault("temperature",0)
            options.setdefault("max_tokens",4096)
            for key,value in structured_call_options(self.delegate).items():
                options.setdefault(key,value)
            request={"messages":messages,"tools":tools,"options":options}
            purpose=self.purpose
            with self.store.db() as db:
                cached=db.execute("SELECT * FROM eval_calls WHERE task_id=? AND provider=? AND model=? AND request_z=? AND status='completed' ORDER BY started_at LIMIT 1",
                    (self.task_id,self.name,self.model_name,pack(request))).fetchone()
            if cached:
                purpose=cached["purpose"]
                raw=json.loads(cached["response_json"])
                text="".join(part.get("text","") for part in raw.get("content",[]) if isinstance(part,dict))
                call_id=self.store.call_start(self.task_id,purpose,self,request)
                usage={"input_tokens":0,"output_tokens":0,"cache_hit":True,"source_call_id":cached["call_id"]}
                response=ModelResponse(text=text,raw=raw,usage=usage,finish_reason="length" if raw.get("stop_reason")=="max_tokens" else "stop")
                self.store.call_end(call_id,response)
                with self.store.db() as db:
                    db.execute("UPDATE eval_calls SET status='cached' WHERE call_id=?",(call_id,))
                self.store.event(self.task_id,"extraction_response_replayed",{"source_call_id":cached["call_id"],"call_id":call_id})
            else:
                response=super().chat(messages,tools=tools,**options)
            if not _original_parseable(response.text):
                if response.finish_reason=="length":
                    raise ValueError("截断响应不能靠JSON外壳恢复")
                normalized=normalize_extraction_json(response.text)
                self.store.event(self.task_id,"extraction_json_normalized",{
                    "version":journal["normalizer"],"original_text_sha256":digest(response.text),
                    "normalized_text_sha256":digest(normalized),"normalized_text":normalized})
                response=response.model_copy(update={"text":normalized})
            return response

    runner.AuditedModel=ReplayModel
    try:
        original_jobs=[]
        for task in failed:
            timeline=args.output/"timelines"/(task["raw_hash"]+".db")
            runner.backup_database(timeline,recovery_dir/(task["raw_hash"]+"-before.db"))
            connection=sqlite3.connect(timeline)
            connection.row_factory=sqlite3.Row
            try:
                jobs=[dict(row) for row in connection.execute("SELECT * FROM jobs WHERE job_type='memory.extract' AND status='terminal_failed'")]
                original_jobs.extend({"raw_hash":task["raw_hash"],**job} for job in jobs)
                with connection:
                    connection.execute("UPDATE jobs SET status='pending',available_at=?,completed_at=NULL,lease_owner=NULL,lease_token=NULL,lease_expires_at=NULL,revision=revision+1 WHERE job_type='memory.extract' AND status='terminal_failed'",(int(time.time()*1000),))
            finally:
                connection.close()
            store.event(task["task_id"],"bootstrap_recovery_started",{"original_error":task["error"],"normalizer":journal["normalizer"]})
            with store.db() as db:
                db.execute("UPDATE eval_tasks SET status='pending',error=NULL WHERE task_id=?",(task["task_id"],))
        journal["original_jobs"]=original_jobs
        (recovery_dir/"journal.json").write_text(dumps(journal),encoding="utf-8")
        with store.db() as db:
            db.execute("UPDATE eval_runs SET status='partial' WHERE run_id=?",(args.run_id,))
        continue_run(args)
    finally:
        runner.AuditedModel=base_model
        journal["finished_at"]=time.time()
        with store.db() as db:
            journal["final_run_status"]=db.execute("SELECT status FROM eval_runs WHERE run_id=?",(args.run_id,)).fetchone()[0]
        (recovery_dir/"journal.json").write_text(dumps(journal),encoding="utf-8")


if __name__=="__main__":
    from golden_eval import DATABASE
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database",type=Path,default=DATABASE)
    parser.add_argument("--output",type=Path,default=ROOT/"data/evals/golden-memory-20261016-v1")
    parser.add_argument("--run-id",default="golden-memory-20261016-v1")
    recover(parser.parse_args())
