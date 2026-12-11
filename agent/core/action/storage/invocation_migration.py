"""将历史扁平身份移入唯一 invocation；不能核验的身份阻止迁移。"""
import json
from agent.types.tools import ToolInvocationContext
from agent.types.memory.scope import IdentityScope, require_scope_key


_IDENTITY_FIELDS = {"agent_id", "actor_id", "role", "scope_key", "session_id", "session_key",
                    "turn_id", "source_message_id", "memory_identity", "memory_scope", "skills", "channel"}


def _convert(conn, context, scope_key):
    if "invocation" in context:
        return context
    session_id = context["session_id"]
    session = conn.execute("SELECT organization_id,tenant_id,user_id,project_id,channel,scope_key "
                           "FROM sessions WHERE session_id=?", (session_id,)).fetchone()
    identity = context.get("memory_identity") or context.get("memory_scope")
    scope = IdentityScope.model_validate(identity) if identity else None
    if scope is None and session and session[5] == scope_key:
        scope = IdentityScope(organization_id=session[0], tenant_id=session[1],
                              user_id=session[2], project_id=session[3])
    invocation = ToolInvocationContext(agent_id=context.get("agent_id", "main"),
        actor_id=context.get("actor_id", ""), role=context.get("role", "user"),
        session_id=session_id, session_key=context.get("session_key", ""),
        turn_id=context["turn_id"], source_message_id=context["source_message_id"],
        memory_scope=scope, channel=context.get("channel") or (session[4] if session else ""))
    if scope is not None:
        require_scope_key(scope, scope_key)
    elif invocation.scope_key != scope_key:
        raise ValueError("历史 Action 缺少可核验的身份，迁移未应用")
    return {**{key: value for key, value in context.items() if key not in _IDENTITY_FIELDS},
        "invocation": {"agent_id": invocation.agent_id, "actor_id": invocation.actor_id,
            "role": invocation.role, "session_id": invocation.session_id,
            "session_key": invocation.session_key, "turn_id": invocation.turn_id,
            "source_message_id": invocation.source_message_id, "channel": invocation.channel,
            "memory_scope": scope.model_dump(mode="json") if scope else None,
            "idempotency_key": None}}


def migrate_invocation_contexts(conn):
    for entry_id, scope_key, payload in conn.execute("SELECT entry_id,scope_key,payload_json FROM action_items").fetchall():
        item = json.loads(payload)
        if not item.get("context") or "invocation" in item["context"]:
            continue
        item["context"] = _convert(conn, item["context"], scope_key)
        conn.execute("UPDATE action_items SET payload_json=? WHERE entry_id=?",
                     (json.dumps(item, ensure_ascii=False), entry_id))
    for scope_key, turn_id, payload in conn.execute("SELECT scope_key,turn_id,context_json FROM action_turns").fetchall():
        context = _convert(conn, json.loads(payload), scope_key)
        conn.execute("UPDATE action_turns SET context_json=? WHERE scope_key=? AND turn_id=?",
                     (json.dumps(context, ensure_ascii=False), scope_key, turn_id))
