CREATE TABLE memory_trace_events (
 id TEXT PRIMARY KEY NOT NULL,
 turn_id TEXT REFERENCES turns(turn_id), job_id TEXT REFERENCES memory_jobs(id),
 parent_id TEXT REFERENCES memory_trace_events(id),
 event_type TEXT NOT NULL CHECK(event_type IN ('load','recall','candidate','request','injection','extract','extract_decision','reflection','reflection_apply','model_call')),
 iteration INTEGER CHECK(iteration>=1), attempt INTEGER CHECK(attempt>=1),
 source_ref TEXT, source_version TEXT, status TEXT NOT NULL, reason TEXT,
 created_at INTEGER NOT NULL, duration_ms INTEGER CHECK(duration_ms>=0),
 query_text TEXT, terms_json TEXT CHECK(terms_json IS NULL OR json_valid(terms_json)),
 bm25_score REAL, score REAL, rank INTEGER CHECK(rank>=1), char_count INTEGER CHECK(char_count>=0),
 related_refs_json TEXT CHECK(related_refs_json IS NULL OR json_valid(related_refs_json)),
 provider TEXT, model TEXT, usage_json TEXT CHECK(usage_json IS NULL OR json_valid(usage_json))
);
CREATE INDEX idx_memory_trace_turn ON memory_trace_events(turn_id,created_at);
CREATE INDEX idx_memory_trace_job ON memory_trace_events(job_id,created_at);
CREATE INDEX idx_memory_trace_time ON memory_trace_events(created_at);
CREATE INDEX idx_memory_trace_source ON memory_trace_events(source_ref);
UPDATE memory_jobs SET result_json=json_remove(result_json,'$.trace_id')
 WHERE result_json IS NOT NULL AND json_type(result_json,'$.trace_id') IS NOT NULL;
DROP TABLE trace_items;
DROP TABLE traces;
