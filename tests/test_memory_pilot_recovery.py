"""用本轮真实失败的最小模式验证恢复，不调用模型。"""
import json
from types import SimpleNamespace

import pytest

from agent.core.memory.memory_extractor import MemoryExtractor
from scripts.recover_memory_pilot import normalize_extraction_json


CAPTURED = '''好的，我先仔细复核所有对话原文。\n\n```json
{"cards":[],"skipped":[{"source_message_ids":["m-1"],"source_tool_call_ids":[],"reason_code":"transient_task","reason":"将\\'待确认项\\'改成问题列表，是本次任务要求。"}]}
```'''


class ReplayModel:
    name="captured"
    model_name="offline"

    def chat(self,*_args,**_kwargs):
        return SimpleNamespace(text=normalize_extraction_json(CAPTURED),usage={})


def test_captured_failure_reaches_real_extractor_parser_without_network():
    result=MemoryExtractor(ReplayModel(),None)._request([{"role":"user","content":"已保存来源"}],[])
    assert result["cards"]==[]
    assert result["skipped"][0]["reason"]=="将'待确认项'改成问题列表，是本次任务要求。"


def test_normalization_preserves_source_quotes_and_existing_escapes():
    body={"cards":[{"evidence_quotes":{"tool-1":"C:\\'folder\\file.py\n原文：不要发送。"}}],"skipped":[]}
    assert json.loads(normalize_extraction_json("说明\n```json\n"+json.dumps(body,ensure_ascii=False)+"\n```"))==body


@pytest.mark.parametrize("text",['{"cards":[],"skipped":',
    '{"cards":[],"skipped":[]}\n{"cards":[],"skipped":[]}',
    '{"cards":[],"cards":[1],"skipped":[]}'])
def test_ambiguous_truncated_or_duplicate_results_are_not_repaired_by_guessing(text):
    with pytest.raises(ValueError):
        normalize_extraction_json(text)
