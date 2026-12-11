from types import SimpleNamespace
from agent.core.memory.tools import MemoryAdapter
from agent.types.tools import ToolCallResult, ToolInvocationContext, tool_output


def test_action_revision_annotation_preserves_readable_view_and_result_budget():
    class Read:
        name = "memory_read"
        def execute(self, arguments, *, context):
            self.context = context
            return ToolCallResult(output=tool_output("正文：原文", reference="card:actual", source="card",
                content="原文", offset=0, next_offset=None, total_chars=2, context=()))
    tool = Read()
    adapter = MemoryAdapter(tool, None)
    adapter.resource = lambda arguments, context: ("card:actual", "2")
    context = SimpleNamespace(invocation=ToolInvocationContext(session_id="s", turn_id="t",
        session_key="key", source_message_id="m"))
    result = adapter.invoke({"reference": "card:actual"}, context, idempotency_key="read")
    assert result.output["revision"] == 2
    assert result.text.startswith("工具：memory_read")
    assert "版本：2" in result.text and "原文" in result.text
    assert not hasattr(tool.context, "result_token_budget")
    assert tool.context.idempotency_key == "read"
    assert len(result.text.encode("utf-8")) <= 900
