"""在已保存的冻结源码中恢复实验，避免覆盖共享工作区的并行修改。"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import zipfile

ROOT=Path(__file__).resolve().parents[1]


def launch(args):
    output=args.output.resolve()
    with sqlite3.connect((output/"results.db").as_uri()+"?mode=ro",uri=True) as db:
        config=json.loads(db.execute("SELECT config_json FROM eval_runs WHERE run_id=?",(args.run_id,)).fetchone()[0])
    frozen=output/"recovery/frozen_workspace"
    frozen.mkdir(parents=True,exist_ok=True)
    manifest={"frozen_root":str(frozen),"files":{},"overlay":{}}
    with zipfile.ZipFile(output/"source-implementation.zip") as archive:
        for relative,expected in config["files"].items():
            content=archive.read(relative.replace("\\","/"))
            if hashlib.sha256(content).hexdigest()!=expected:
                old=subprocess.run(["git","show",":"+relative.replace("\\","/")],cwd=ROOT,capture_output=True,check=True).stdout
                candidates=[old,old.replace(b"\r\n",b"\n"),old.replace(b"\r\n",b"\n").replace(b"\n",b"\r\n")]
                content=next((value for value in candidates if hashlib.sha256(value).hexdigest()==expected),None)
                if content is None:
                    raise ValueError("不能恢复冻结字节："+relative)
            destination=frozen/relative
            if not destination.resolve().is_relative_to(frozen.resolve()):
                raise ValueError("快照路径越过隔离目录")
            destination.parent.mkdir(parents=True,exist_ok=True)
            destination.write_bytes(content)
            manifest["files"][relative]=expected
    for relative in ("agent/__init__.py","logging/__init__.py","logging/loggingTool.py",
                     "scripts/recover_memory_pilot.py","scripts/continue_memory_pilot.py"):
        destination=frozen/relative
        destination.parent.mkdir(parents=True,exist_ok=True)
        content=(ROOT/relative).read_bytes()
        destination.write_bytes(content)
        manifest["overlay"][relative]=hashlib.sha256(content).hexdigest()
    # Historical frozen sources may still require their original vocabulary artifact.
    if "tokenizer_sha256" in config:
        tokenizer=ROOT/"data/tokenizers/deepseek-v4-flash/tokenizer.json"
        if hashlib.sha256(tokenizer.read_bytes()).hexdigest()!=config["tokenizer_sha256"]:
            raise ValueError("官方词表与冻结指纹不同")
        target=frozen/"data/tokenizers/deepseek-v4-flash/tokenizer.json"
        target.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(tokenizer,target)
    old_continuation=output/"continuation.json"
    original_continuation=output/"recovery/original-continuation.json"
    if old_continuation.exists() and not original_continuation.exists():
        shutil.copyfile(old_continuation,original_continuation)
    (output/"recovery/frozen-source-manifest.json").write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding="utf-8")
    from dotenv import load_dotenv
    load_dotenv(ROOT/".env")
    environment=dict(os.environ)
    environment.update(PYTHONIOENCODING="utf-8",PYTHONPATH=str(frozen),
        DOUBAO_BASE_URL=config["main_url"],MODEL="deepseek-v4-flash",MODEL_PROVIDER="doubao",
        JEV_BASE_URL=config["judge_url"],JEV_MODEL=config["judge_model"],
        MEMORY_JEV_BASE_URL=config["judge_url"],MEMORY_JEV_MODEL=config["judge_model"])
    print(json.dumps({"event":"frozen_workspace_ready","files":len(manifest["files"]),"frozen_root":str(frozen),"original_workspace_modified":False},ensure_ascii=False),flush=True)
    command=[sys.executable,str(frozen/"scripts/recover_memory_pilot.py"),"--output",str(output),
             "--database",str(args.database.resolve()),"--run-id",args.run_id]
    raise SystemExit(subprocess.run(command,cwd=frozen,env=environment).returncode)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database",type=Path,default=ROOT/"data/evals/complex-300k-v2-final-answer.db")
    parser.add_argument("--output",type=Path,default=ROOT/"data/evals/golden-memory-20261016-v1")
    parser.add_argument("--run-id",default="golden-memory-20261016-v1")
    launch(parser.parse_args())
