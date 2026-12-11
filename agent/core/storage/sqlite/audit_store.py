"""Append-only management audit."""
from .codec import milliseconds
from agent.types.observability import ObservabilityConfig

class SqliteAuditStore:
    def __init__(self, db, *, config=None):
        self.config = config or ObservabilityConfig()
        self.db = db

    def append(self, entry):
        entry=entry.model_copy(update={"content_preview":entry.content_preview[:self.config.audit_preview_chars]})
        with self.db.write() as conn:
            conn.execute("INSERT INTO audit_events VALUES (?,?,?,?,?,?,?,?)",
                (entry.audit_id,entry.actor,entry.op,entry.target,entry.turn_id,
                 entry.scope_key,milliseconds(entry.at),entry.model_dump_json()))
        return entry.audit_id

    def list_recent(self, n=None):
        n = self.config.audit_list_limit if n is None else n
        from agent.types.storage import AuditEntry
        with self.db.read() as conn:
            rows=conn.execute("SELECT payload_json FROM audit_events ORDER BY created_at DESC,audit_id DESC LIMIT ?",
                              (max(1,min(n,self.config.max_audit_list_limit)),)).fetchall()
        return [AuditEntry.model_validate_json(r[0]) for r in rows]
