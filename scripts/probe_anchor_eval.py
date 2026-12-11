"""对冻结评测长例执行一次正式 Anchor 压缩；题库始终以只读方式访问。"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys
from threading import Event, Lock
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.golden_eval import DATABASE, make_session, safe_error, is_quota
from scripts.run_golden_cached_jev import cache_frames, release, NoJudge
from agent.core import provider
from agent.core.perception.perception_anchor import (
    ModelAnchorBuilder, _split_anchor_turns, anchor_turn_payload,
)
from agent.core.perception.perception_engine import PerceptionBuilder, _last_input_usage
from agent.core.perception.perception_trace import PerceptionTrace
from agent.types.context import render_anchor, ANCHOR_SECTIONS
from agent.types.conversation import Message
from agent.types.perception.admission import AdmissionPolicy
from agent.types.perception.anchor import AnchorConfig
from agent.types.perception.engine import PerceptionConfig


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def load_example(scenario, source_run):
    with sqlite3.connect(DATABASE.resolve().as_uri() + "?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        raw = db.execute("SELECT r.*,s.title FROM raw_versions r JOIN scenarios s USING(scenario_id) "
                         "WHERE r.scenario_id=? AND r.variant='long'", (scenario,)).fetchone()
        if raw is None:
            raise ValueError("长版场景不存在")
        checkpoint = db.execute("SELECT * FROM checkpoints WHERE raw_hash=? ORDER BY ordinal DESC LIMIT 1",
                                (raw["raw_hash"],)).fetchone()
        question = db.execute("SELECT question_id,question_json FROM questions WHERE scenario_id=? "
                              "AND json_extract(question_json,'$.checkpoint_id')=? ORDER BY question_id LIMIT 1",
                              (scenario, checkpoint["checkpoint_id"])).fetchone()
        rows = [json.loads(row[0]) for row in db.execute(
            "SELECT message_json FROM messages WHERE raw_hash=? AND seq<=? ORDER BY seq",
            (raw["raw_hash"], checkpoint["end_seq"]))]
        source_task = db.execute("SELECT task_id FROM eval_tasks WHERE run_id=? AND question_id=? "
                                 "AND raw_hash=? AND condition='compressed'",
                                 (source_run, question["question_id"], raw["raw_hash"])).fetchone()
        if source_task is None:
            raise ValueError("所选场景没有可复用的 JEV 源任务")
        records = [dict(row) for row in db.execute(
            "SELECT iteration,message_id,verdict_json FROM eval_jev_decisions WHERE task_id=? "
            "ORDER BY iteration,message_id", (source_task["task_id"],))]
    return dict(raw), dict(checkpoint), json.loads(question["question_json"]), rows, records, source_task["task_id"]


class RecordedModel:
    """完整保存本次实际请求和结果；认证信息始终只由正式模型适配器持有。"""

    def __init__(self, delegate, directory, *, max_calls):
        self.delegate, self.directory = delegate, directory
        self.name, self.model_name = delegate.name, delegate.model_name
        self.lock, self.stopped = Lock(), Event()
        self.count = self.active = self.peak = 0
        self.max_calls = max_calls

    def chat(self, messages, tools=None, **options):
        with self.lock:
            if self.stopped.is_set() or self.count >= self.max_calls:
                raise RuntimeError("探针已停止新增模型调用")
            self.count += 1
            index = self.count
            self.active += 1
            self.peak = max(self.peak, self.active)
        phase = re.search(r"(?m)^phase: (\w+)$", messages[1]["content"])[1]
        write_json(self.directory / f"{index:02d}-request.json", {
            "phase": phase, "messages": messages, "tools": tools, "options": options,
        })
        print(json.dumps({"event": "model_start", "call": index, "phase": phase}, ensure_ascii=False), flush=True)
        started = time.perf_counter()
        try:
            response = self.delegate.chat(messages, tools=tools, **options)
            record = dict(phase=phase, text=response.text, usage=response.usage,
                          finish_reason=response.finish_reason, elapsed_seconds=time.perf_counter()-started)
            write_json(self.directory / f"{index:02d}-response.json", record)
            print(json.dumps({"event": "model_finished", "call": index, "phase": phase,
                              "seconds": round(record["elapsed_seconds"], 2), "usage": response.usage},
                             ensure_ascii=False), flush=True)
            return response
        except Exception as exc:
            import httpx
            if is_quota(exc) or isinstance(exc, httpx.RequestError):
                self.stopped.set()
            write_json(self.directory / f"{index:02d}-response.json", {
                "phase": phase, "error": safe_error(exc), "elapsed_seconds": time.perf_counter()-started,
            })
            print(json.dumps({"event": "model_failed", "call": index, "error": safe_error(exc)},
                             ensure_ascii=False), flush=True)
            raise
        finally:
            with self.lock:
                self.active -= 1


def model_from_configuration():
    if provider.MODEL_PROVIDER == "doubao":
        from agent.core.model.doubao import DoubaoModel
        return DoubaoModel()
    if provider.MODEL_PROVIDER == "claude":
        from agent.core.model.claude import ClaudeModel
        return ClaudeModel()
    from agent.core.model.deepseek import DeepSeekModel
    return DeepSeekModel()


from agent.types.eval.probe_anchor_eval import ProbeAnchorEvalConfig
_CONFIG = ProbeAnchorEvalConfig()

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", default="code_debug_04")
    parser.add_argument("--source-run", default="golden-ablation-20261015-v3")
    parser.add_argument("--keep-recent-turns", type=int, default=AnchorConfig().keep_recent_turns)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    stamp = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d-%H%M%S")
    output = args.output or ROOT / "data" / "evals" / f"anchor-preview-{args.scenario}-{stamp}"
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    calls_directory = output / "model-calls"
    calls_directory.mkdir()
    raw, checkpoint, question, rows, records, source_task = load_example(args.scenario, args.source_run)
    session = make_session(rows, "anchor-preview-" + stamp)
    session.add_message(Message(role="user", message_id="anchor-preview-current-question", content_text=question["text"]))
    original = session.model_dump(mode="json")
    fingerprint = hashlib.sha256(json.dumps(rows, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    frames = cache_frames(records, {row["message_id"] for row in rows})
    released = release(session, frames, 1)
    # 空 bands 固定复用原 action，避免本探针的强制压缩阈值升级历史 JEV 定案。
    policy = AdmissionPolicy(mode=_CONFIG.main_mode, bands=(), max_judged=_CONFIG.main_max_judged)
    projected = PerceptionBuilder(
        config=PerceptionConfig(anchor_config=AnchorConfig(enabled=_CONFIG.main_enabled)), admission_policy=policy, context_judge=NoJudge(),
    ).build(session)
    config = PerceptionConfig(anchor_config=AnchorConfig(compression_trigger_tokens=_CONFIG.main_compression_trigger_tokens, output_token_limit=None, keep_recent_turns=args.keep_recent_turns))
    trace = PerceptionTrace()
    compression = PerceptionBuilder(config=config, admission_policy=policy, context_judge=NoJudge(), trace=trace)
    loaded = compression._load(session, blocks=(), ephemeral_prompt=None)
    turns = loaded.history_turns
    keep = config.anchor_config.keep_recent_turns
    reported_input = _last_input_usage(session)
    chosen = turns[:max(0, len(turns) - keep)] if reported_input is not None and reported_input >= config.anchor_config.compression_trigger_tokens else ()
    candidates = [anchor_turn_payload(turn, index) for index, turn in enumerate(chosen)]
    parts = _split_anchor_turns(candidates, config.anchor_config) if candidates else ()
    max_calls = config.anchor_config.max_attempts * (len(parts) + 1 if len(parts) > 1 else 1)
    retained = turns[len(chosen):]
    manifest = {
        "scenario": args.scenario, "title": raw["title"], "variant": "long", "raw_hash": raw["raw_hash"],
        "source_database": str(DATABASE), "checkpoint": checkpoint["checkpoint_id"], "fixture_is_simulated": True,
        "source_run": args.source_run, "source_task": source_task, "question": question["text"],
        "history_message_count": len(rows), "history_turn_count": sum(row["role"] == "user" for row in rows),
        "history_chars": sum(len(row["content"]) for row in rows), "source_messages_sha256": fingerprint,
        "cached_jev_decisions": len(released), "cached_actions": dict(Counter(session.context_verdicts[mid].action for mid in released)),
        "new_jev_calls": 0, "keep_recent_turns": args.keep_recent_turns, "covered_turns": len(candidates),
        "retained_history_turns": len(retained), "retained_message_ids": [item.message_id for turn in retained for item in turn],
        "retained_user_texts": [turn[0].message.get("content") for turn in retained],
        "segment_turn_counts": [len(part) for part in parts],
        "model_call_limit": max_calls,
        "segments": [{"start_seq": part[0]["start_seq"], "end_seq": part[-1]["end_seq"],
                       "chars": sum(len(message["content"]) for turn in part for message in turn["messages"])} for part in parts],
        "projected_context_chars": sum(len(str(message.get("content") or "")) for message in projected.messages),
        "compression_trigger_tokens": config.anchor_config.compression_trigger_tokens,
        "reported_input_tokens": reported_input,
        "usage_note": "Token 用量只取 provider usage；没有本地估算。",
        "provider": provider.MODEL_PROVIDER, "model": provider.MODEL, "output_directory": str(output),
    }
    write_json(output / "manifest.json", manifest)
    write_json(output / "projected-segments.json", candidates)
    print(json.dumps(manifest, ensure_ascii=False), flush=True)
    if not args.execute or not candidates:
        return
    recorded = RecordedModel(model_from_configuration(), calls_directory, max_calls=max_calls)
    builder = ModelAnchorBuilder(recorded, config=config.anchor_config)
    compression._anchor_builder = builder
    started = time.perf_counter()
    try:
        result = compression.build(session, trace_id="anchor-preview", iteration=1)
        elapsed = time.perf_counter()-started
        snapshot = trace.get("anchor-preview")
        calls = snapshot.builds[0].auxiliary_calls if snapshot else ()
        write_json(output / "result.json", result.model_dump(mode="json"))
        write_json(output / "calls.json", [call.model_dump(mode="json") for call in calls])
        if result.anchor is None or not result.anchor_updated:
            raise RuntimeError("Anchor 未生成：" + str(result.metrics.anchor_error_code))
        rendered = render_anchor(result.anchor)
        (output / "anchor.txt").write_text(rendered, encoding="utf-8")
        write_json(output / "anchor.json", result.anchor.model_dump(mode="json"))
        original["context_verdicts"] = session.model_dump(mode="json")["context_verdicts"]
        assert session.model_dump(mode="json") == original, "压缩改变了原始会话"
        sources = {source for slot, _ in ANCHOR_SECTIONS for fact in getattr(result.anchor, slot) for source in fact.source_message_ids}
        visible = {row["message_id"]: row for row in rows}
        assert sources <= set(visible), "来源存在越界"
        assert not sources.intersection(manifest["retained_message_ids"]), "Anchor 引用近期保留区"
        retained_ids = set(manifest["retained_message_ids"])
        retained_contents = [compression._map_message(message) for message in session.messages if message.message_id in retained_ids]
        # 近期工具消息可能继续采用 JEV 投影，只核对完整轮次和用户消息保持原文。
        for message in retained_contents:
            if message["role"] == "user":
                assert message in result.messages
        final_context_chars = sum(len(str(message.get("content") or "")) for message in result.messages)
        totals = {"input_tokens": sum(call.input_token_count for call in calls) if all(call.input_token_count is not None for call in calls) else None,
                  "output_tokens": sum(call.output_token_count for call in calls) if all(call.output_token_count is not None for call in calls) else None}
        summary = {**manifest, "elapsed_seconds": elapsed, "model_call_count": recorded.count,
                   "max_parallel_calls": recorded.peak, "builder_attempts": result.metrics.anchor_builder_attempts,
                   "anchor_chars": len(rendered), "final_context_chars": final_context_chars,
                   "unique_source_count": len(sources), "source_ids_valid": True, "history_unchanged": True,
                   "slot_fact_counts": {slot: len(getattr(result.anchor, slot)) for slot, _ in ANCHOR_SECTIONS},
                   "actual_model_usage": totals, "metrics": result.metrics.model_dump(mode="json")}
        write_json(output / "summary.json", summary)
        report = [f"# Anchor 长代码示例：{raw['title']}", "",
                  "本次真实调用当前模型压缩冻结的模拟 eval 场景；历史中的命令和测试结果没有重新执行。", "",
                  f"- 原始历史：{len(rows)} 条消息，{manifest['history_chars']:,} 字符，{manifest['history_turn_count']} 个完整用户轮次。",
                  f"- 保留最近 {args.keep_recent_turns} 轮原文；压缩较早 {len(candidates)} 轮，分段轮数为 {manifest['segment_turn_counts']}。",
                  f"- 复用 {len(released)} 条首轮 JEV 定案；没有新增判官调用，未缓存条目保持原文。",
                  f"- 墙钟耗时：{elapsed:.2f} 秒；模型调用 {recorded.count} 次；最大同时在途 {recorded.peak}。",
                  f"- Anchor：{len(rendered):,} 字符；完整最终上下文：{final_context_chars:,} 字符（仍包含最近保留轮次）。",
                  f"- 真实模型输入/输出用量：{totals['input_tokens']} / {totals['output_tokens']} tokens，包含全部提取与合并请求。",
                  f"- 来源：{len(sources)} 个真实消息 ID，全属于本次覆盖范围；原始消息保持不变。", "",
                  "## 主模型实际收到的 Anchor", "", "```text", rendered, "```", "",
                  "## 最近保留的用户轮次", ""]
        for index, turn in enumerate(retained, 1):
            report.extend((f"{index}. `{turn[0].message_id}`：{turn[0].message.get('content')}", ""))
        report.extend(("## 计量说明", "", manifest["usage_note"], "",
                       "真实请求及响应位于 model-calls/；完整结构化结果见 anchor.json；manifest.json 记录来源、分段与保留范围。"))
        (output / "report.md").write_text("\n".join(report), encoding="utf-8")
        print(json.dumps({"event": "completed", "report": str(output / "report.md"), "summary": summary}, ensure_ascii=False), flush=True)
    except Exception as exc:
        write_json(output / "failure.json", {"error": safe_error(exc), "elapsed_seconds": time.perf_counter()-started})
        snapshot = trace.get("anchor-preview")
        if snapshot:
            write_json(output / "trace.json", snapshot.model_dump(mode="json"))
        print(json.dumps({"event": "failed", "error": safe_error(exc), "output": str(output)}, ensure_ascii=False), flush=True)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
