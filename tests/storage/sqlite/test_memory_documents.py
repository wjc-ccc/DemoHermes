"""Document registration, independent histories and lossless legacy migration."""
from pathlib import Path
import shutil

import pytest

from agent.core.memory.memory_context_loader import MemoryContextLoader
from agent.core.storage.sqlite import migrations
from agent.core.storage.sqlite.catalog import list_catalog, read_table_page
from agent.core.storage.sqlite.markdown_documents import MarkdownDocuments
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.types.memory.items import content_sha256
from agent.types.memory.layers import MemoryLayer
from agent.types.memory.scope import IdentityScope


def test_each_loaded_markdown_has_its_own_history_and_unchanged_loads_do_not_append(tmp_path):
    storage = RuntimeStorage.open(tmp_path / "agent.db")
    policy, other_policy, project = (tmp_path / name for name in ("POLICY.md", "RULES.md", "PROJECT.md"))
    for path in (policy, other_policy, project):
        path.write_text(path.stem + " v1", encoding="utf-8")
    scope = IdentityScope(tenant_id="web", user_id="alice", project_id="p1")
    documents = MarkdownDocuments(tmp_path / "memory", storage.db,
                                  policy_paths=(policy, other_policy), project_paths=(project,))
    loader = MemoryContextLoader(tmp_path / "memory", documents=documents, document_registry=storage.documents)
    first = loader.freeze(scope, session_id="s1")
    loader.freeze(scope, session_id="s2")
    identities = {Path(item.book.path).name: item.reference.partition(":")[2] for item in first.documents}
    with storage.db.read() as conn:
        assert conn.execute("SELECT count(*) FROM memory_documents").fetchone()[0] == 4
        assert conn.execute("SELECT count(*) FROM memory_document_versions").fetchone()[0] == 4
    policy.write_text("POLICY v2", encoding="utf-8")
    documents.read(scope, MemoryLayer.POLICY, policy)
    # Different user documents share neither identity nor revision numbering.
    notes = tmp_path / "memory" / scope.storage_key / "notes.md"
    notes.parent.mkdir(parents=True, exist_ok=True)
    notes.write_text("notes v1", encoding="utf-8")
    documents.read(scope, MemoryLayer.USER, notes)
    with storage.db.read() as conn:
        assert conn.execute("SELECT revision,content FROM memory_document_versions WHERE document_id=? ORDER BY revision",
                            (identities["POLICY.md"],)).fetchall() == [(1, "POLICY v1"), (2, "POLICY v2")]
        for name in ("RULES.md", "PROJECT.md", "MEMORY.md"):
            assert conn.execute("SELECT revision FROM memory_document_versions WHERE document_id=?",
                                (identities[name],)).fetchall() == [(1,)]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_preview_does_not_change_registration_or_versions_and_scopes_stay_isolated(tmp_path):
    storage = RuntimeStorage.open(tmp_path / "agent.db")
    documents = MarkdownDocuments(tmp_path / "memory", storage.db)
    scope = IdentityScope(tenant_id="a", user_id="same-name")
    other = IdentityScope(tenant_id="b", user_id="same-name")
    initial = documents.read(scope)
    documents.replace_user(scope, "private version", expected_hash=initial.disk_hash, actor="human", reason="test")
    path = Path(initial.snapshot.path)
    with storage.db.read() as conn:
        before = conn.execute("SELECT * FROM memory_documents").fetchall()
        versions = conn.execute("SELECT * FROM memory_document_versions").fetchall()
    path.write_text("unregistered edit", encoding="utf-8")
    assert documents.read(scope, persist=False).snapshot.content == "unregistered edit"
    assert documents.read_revision(other, 2) is None
    assert documents.read_revision(scope, 2) == "private version"
    with storage.db.read() as conn:
        assert conn.execute("SELECT * FROM memory_documents").fetchall() == before
        assert conn.execute("SELECT * FROM memory_document_versions").fetchall() == versions


def test_catalog_exposes_only_registration_fields_and_links_version_fields(tmp_path):
    storage = RuntimeStorage.open(tmp_path / "agent.db")
    documents = MarkdownDocuments(tmp_path / "memory", storage.db)
    documents.read(IdentityScope(user_id="alice"))
    databases = {"runtime": storage.db.path}
    tables = list_catalog(databases)["databases"][0]["tables"]
    registered = next(table for table in tables if table["name"] == "memory_documents")
    assert registered["module_id"] == "memory"
    assert all(table["name"] != "context_documents" for table in tables)
    assert "正文" in registered["description"]
    page = read_table_page(databases, "runtime", "memory_documents", limit=10, offset=0,
                           filters={"type": "long_term_fact"})
    assert page["total"] == 1
    assert "layer" not in page["filter_options"]
    assert "content" not in page["rows"][0]
    versions = next(table for table in tables if table["name"] == "memory_document_versions")
    link = next(column for column in versions["columns"] if column["name"] == "document_id")
    assert "memory_documents.document_id" in link["description"]


def _old_storage(tmp_path, monkeypatch):
    old_schema = tmp_path / "old-schema"
    old_schema.mkdir()
    for path in migrations._SCHEMA_DIR.glob("*.sql"):
        if path.stem < "019_memory_documents":
            shutil.copyfile(path, old_schema / path.name)
    with monkeypatch.context() as patch:
        patch.setattr(migrations, "_SCHEMA_DIR", old_schema)
        return RuntimeStorage.open(tmp_path / "agent.db")


def _old_document(conn, scope, identity, path):
    conn.execute(
        "INSERT INTO context_documents "
        "(id,layer,type,scope_key,user_id,path,content_hash,last_loaded_at,created_at,updated_at) "
        "VALUES (?,'user','long_term_fact',?,?,?,?,1,1,1)",
        (identity, scope.storage_key, scope.user_id, str(path), content_sha256("v2")),
    )


def _old_versions(conn, scope):
    conn.executemany(
        "INSERT INTO memory_document_versions VALUES (?,?,?,?,?,?,?,?)",
        [(scope.storage_key, 1, "v1", content_sha256("v1"), "human", "external_edit", None, 1),
         (scope.storage_key, 2, "v2", content_sha256("v2"), "model", "user request", "message:m1", 2)],
    )


@pytest.mark.parametrize("registered", [True, False])
def test_migration_preserves_ids_history_and_binds_unregistered_manuals(tmp_path, monkeypatch, registered):
    storage = _old_storage(tmp_path, monkeypatch)
    scope = IdentityScope(tenant_id="cli", user_id="alice")
    # A custom root proves migration must not guess unregistered file locations.
    root = tmp_path / "custom-root"
    path = root / scope.storage_key / "MEMORY.md"
    path.parent.mkdir(parents=True)
    path.write_text("v2", encoding="utf-8")
    with storage.db.write() as conn:
        if registered:
            _old_document(conn, scope, "stable-existing-id", path)
            _old_document(conn, scope, "unrelated-notes", path.with_name("notes.md"))
        _old_versions(conn, scope)
    storage = RuntimeStorage.open(storage.db.path)
    with storage.db.read() as conn:
        identity, saved_path = conn.execute(
            "SELECT document_id,path FROM memory_documents WHERE scope_key=? AND (path IS NULL OR path=?)",
            (scope.storage_key, str(path)),
        ).fetchone()
        if registered:
            assert identity == "stable-existing-id"
        else:
            assert saved_path is None
        assert conn.execute("SELECT document_id,revision,content,source_ref FROM memory_document_versions ORDER BY revision").fetchall() == [
            (identity, 1, "v1", None), (identity, 2, "v2", "message:m1")]
    documents = MarkdownDocuments(root, storage.db)
    if not registered:
        # A different file with the same basename must not claim the old manual.
        nested = path.parent / "notes" / "MEMORY.md"
        nested.parent.mkdir()
        nested.write_text("unrelated", encoding="utf-8")
        documents.read(scope, MemoryLayer.USER, nested)
        with storage.db.read() as conn:
            assert conn.execute("SELECT path FROM memory_documents WHERE document_id=?", (identity,)).fetchone() == (None,)
    assert documents.read_revision(scope, 1) == "v1"
    assert documents.read(scope).revision == 2
    assert documents.read_revision(scope, 2) == "v2"
    with storage.db.read() as conn:
        assert conn.execute("SELECT path,user_id FROM memory_documents WHERE document_id=?", (identity,)).fetchone() == (str(path), "alice")
        assert conn.execute("SELECT count(*) FROM memory_document_versions WHERE document_id=?", (identity,)).fetchone()[0] == 2
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    RuntimeStorage.open(storage.db.path)


def test_ambiguous_legacy_document_migration_rolls_back_without_losing_history(tmp_path, monkeypatch):
    storage = _old_storage(tmp_path, monkeypatch)
    scope = IdentityScope(user_id="alice")
    with storage.db.write() as conn:
        _old_document(conn, scope, "first", tmp_path / "a" / "MEMORY.md")
        _old_document(conn, scope, "second", tmp_path / "b" / "MEMORY.md")
        _old_versions(conn, scope)
    with pytest.raises(RuntimeError, match="无法唯一关联"):
        RuntimeStorage.open(storage.db.path)
    with storage.db.read() as conn:
        assert conn.execute("SELECT count(*) FROM context_documents").fetchone()[0] == 2
        assert conn.execute("SELECT revision,content FROM memory_document_versions ORDER BY revision").fetchall() == [(1, "v1"), (2, "v2")]
        assert not conn.execute("SELECT 1 FROM schema_migrations WHERE version='019_memory_documents'").fetchone()
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='memory_documents'").fetchone()
