"""Preserve document IDs and manual revisions when splitting the document tables."""
from __future__ import annotations

import hashlib
from pathlib import PurePosixPath


def migrate_memory_documents(conn):
    scopes = conn.execute("SELECT DISTINCT scope_key FROM memory_document_versions_legacy").fetchall()
    for (scope_key,) in scopes:
        documents = conn.execute(
            "SELECT id,path FROM memory_documents WHERE scope_key=? AND type='long_term_fact'",
            (scope_key,),
        ).fetchall()
        manuals = [(identity, path) for identity, path in documents
                   if PurePosixPath(path.replace('\\', '/')).name == 'MEMORY.md']
        exact = [(identity, path) for identity, path in manuals
                 if PurePosixPath(path.replace('\\', '/')).parent.name == scope_key]
        candidates = exact or manuals
        if len(candidates) > 1:
            raise RuntimeError(f"无法唯一关联 MEMORY.md 的历史版本: {scope_key}")
        if candidates:
            document_id = candidates[0][0]
        else:
            # Editing previously did not require registration. Preserve that history
            # without guessing its filesystem path; the next manual read binds it.
            document_id = hashlib.sha256(f"legacy-memory-manual:{scope_key}".encode()).hexdigest()
            latest_hash = conn.execute(
                "SELECT content_hash FROM memory_document_versions_legacy WHERE scope_key=? "
                "ORDER BY revision DESC LIMIT 1", (scope_key,),
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO memory_documents (id,scope_key,type,content_hash) VALUES (?,?,'long_term_fact',?)",
                (document_id, scope_key, latest_hash),
            )
        conn.execute(
            "INSERT INTO memory_document_versions "
            "(document_id,revision,content,content_hash,actor,reason,source_ref,created_at) "
            "SELECT ?,revision,content,content_hash,actor,reason,source_ref,created_at "
            "FROM memory_document_versions_legacy WHERE scope_key=?",
            (document_id, scope_key),
        )
    conn.execute("DROP TABLE memory_document_versions_legacy")
    conn.execute("DROP TABLE memory_documents_legacy")
