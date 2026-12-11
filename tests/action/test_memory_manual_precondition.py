from agent.core.memory.tools import MemoryAdapter
from agent.types.tools import ToolInvocationContext
from agent.core.action.context import ActionContext
from agent.types.action.policy import Toolset
from agent.types.memory.scope import IdentityScope


def _context():
    return ActionContext(
        invocation=ToolInvocationContext(actor_id="user", session_id="session", turn_id="turn",
            source_message_id="message", memory_scope=IdentityScope(user_id="u1")),
        toolset=Toolset(name="default", tools=("memory_edit",)),
    )



def test_missing_manual_fields_are_not_reported_as_stale_version():
    context = _context()
    check_memory = MemoryAdapter(None, None)._edit_error
    assert check_memory(
        {"operation": "manual_replace", "content": "手册", "expected_hash": "abc"},
        context,
    ) == "missing_manual_reason"
    assert check_memory(
        {"operation": "manual_replace", "content": "手册", "reason": "用户要求写入"},
        context,
    ) == "missing_expected_hash"
    assert check_memory(
        {"operation": "manual_replace", "content": "手册", "expected_hash": "abc", "reason": "用户要求写入"},
        context,
    ) is None
