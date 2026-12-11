-- Loaded Markdown locations are separate from their immutable content history.
ALTER TABLE context_documents RENAME TO memory_documents_legacy;
ALTER TABLE memory_document_versions RENAME TO memory_document_versions_legacy;

CREATE TABLE memory_documents (
 id TEXT PRIMARY KEY,
 scope_key TEXT NOT NULL,
 user_id TEXT,
 type TEXT NOT NULL,
 path TEXT,
 content_hash TEXT NOT NULL,
 last_loaded_at INTEGER,
 UNIQUE(scope_key,type,path)
);

INSERT INTO memory_documents (id,scope_key,user_id,type,path,content_hash,last_loaded_at)
 SELECT id,scope_key,user_id,type,path,content_hash,last_loaded_at FROM memory_documents_legacy;

CREATE TABLE memory_document_versions (
 document_id TEXT NOT NULL REFERENCES memory_documents(id),
 revision INTEGER NOT NULL CHECK(revision > 0),
 content TEXT NOT NULL,
 content_hash TEXT NOT NULL,
 actor TEXT NOT NULL,
 reason TEXT NOT NULL,
 source_ref TEXT,
 created_at INTEGER NOT NULL,
 PRIMARY KEY(document_id,revision)
);
-- Legacy manual histories are attached to their document by the migration helper.
