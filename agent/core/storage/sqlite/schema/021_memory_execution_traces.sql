-- Replace old trace evidence only. Domain facts and queued jobs are preserved.
CREATE TABLE memory_traces (
    trace_id TEXT PRIMARY KEY,
    turn_id TEXT NOT NULL UNIQUE REFERENCES turns(turn_id),
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    scope_key TEXT NOT NULL,
    started_at INTEGER NOT NULL,
    finished_at INTEGER NOT NULL,
    status TEXT NOT NULL
);
CREATE INDEX memory_traces_session_time ON memory_traces(session_id, started_at DESC);
CREATE TABLE memory_runs (
    run_id TEXT PRIMARY KEY,
    scope_key TEXT NOT NULL,
    name TEXT NOT NULL,
    started_at INTEGER NOT NULL,
    finished_at INTEGER,
    status TEXT NOT NULL,
    run_json TEXT NOT NULL CHECK(json_valid(run_json))
);
CREATE INDEX memory_runs_time ON memory_runs(started_at DESC);
CREATE TABLE memory_trace_run_links (
    trace_id TEXT NOT NULL REFERENCES memory_traces(trace_id),
    run_id TEXT NOT NULL REFERENCES memory_runs(run_id),
    source_refs_json TEXT NOT NULL CHECK(json_valid(source_refs_json)),
    PRIMARY KEY(trace_id, run_id)
);
CREATE INDEX memory_trace_links_run ON memory_trace_run_links(run_id);
DROP TABLE memory_trace_events;
