"""Markdown 权威文档的派生元数据注册表。"""
from __future__ import annotations

import hashlib
from pathlib import Path

from agent.types.memory.snapshot import MarkdownBookSnapshot
from .database import Database
from .codec import milliseconds


DOCUMENT_TYPES = {"policy": "compliance_rule", "project": "project_rule", "user": "long_term_fact"}
DOCUMENT_LAYERS = {kind: layer for layer, kind in DOCUMENT_TYPES.items()}


def document_id_for(conn, snapshot: MarkdownBookSnapshot) -> str:
    """Keep registered IDs stable, including histories migrated without a known path."""
    path = Path(snapshot.path)
    legacy_manual = (snapshot.layer.value == "user" and path.name == "MEMORY.md"
                     and path.parent.name == snapshot.scope.storage_key)
    row = conn.execute(
        "SELECT document_id FROM memory_documents WHERE scope_key=? AND type=? "
        "AND (path=? OR (? AND path IS NULL)) ORDER BY path IS NULL LIMIT 1",
        (snapshot.scope.storage_key, snapshot.type, snapshot.path, legacy_manual),
    ).fetchone()
    if row:
        return row[0]
    scope = snapshot.scope
    identity = "|".join((snapshot.layer.value, snapshot.path, scope.organization_id or "",
                         scope.tenant_id or "", scope.user_id or "", scope.project_id or ""))
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def register_document(conn, snapshot: MarkdownBookSnapshot) -> str:
    """Record only the location, owner, type, fingerprint and last load time."""
    identity = document_id_for(conn, snapshot)
    conn.execute(
        "INSERT INTO memory_documents (document_id,scope_key,user_id,type,path,content_hash,last_loaded_at) "
        "VALUES (?,?,?,?,?,?,?) ON CONFLICT(document_id) DO UPDATE SET "
        "user_id=excluded.user_id,path=excluded.path,content_hash=excluded.content_hash,"
        "last_loaded_at=excluded.last_loaded_at",
        (identity, snapshot.scope.storage_key, snapshot.scope.user_id, snapshot.type,
         snapshot.path, snapshot.content_hash, milliseconds()),
    )
    return identity


class SqliteDocumentRegistry:
    def __init__(self, db: Database) -> None:
        self.db = db

    def register(self, snapshot: MarkdownBookSnapshot) -> str:
        with self.db.write() as conn:
            return register_document(conn, snapshot)
