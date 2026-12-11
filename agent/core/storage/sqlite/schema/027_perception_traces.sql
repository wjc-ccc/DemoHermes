-- One row per frontend Perception trace. Detail arrays stay in the same row.
-- Requests can arrive before turn commit; an interrupted commit keeps its evidence.
CREATE TABLE perception_traces (
 trace_id TEXT PRIMARY KEY,
 session_id TEXT,
 turn_id TEXT NOT NULL UNIQUE,
 created_at INTEGER NOT NULL,
 status TEXT NOT NULL DEFAULT 'running',
 build_count INTEGER NOT NULL DEFAULT 0,
 build_duration_ms INTEGER NOT NULL DEFAULT 0,
 trigger_input_tokens INTEGER,
 compression_trigger_tokens INTEGER,
 admission_projected_count INTEGER NOT NULL DEFAULT 0,
 protected_error_missing_count INTEGER NOT NULL DEFAULT 0,
 anchor_status TEXT NOT NULL DEFAULT 'not_needed',
 anchor_covered_turns INTEGER NOT NULL DEFAULT 0,
 anchor_builder_attempts INTEGER NOT NULL DEFAULT 0,
 anchor_error_code TEXT,
 admission_mode TEXT NOT NULL DEFAULT 'off',
 admission_candidates INTEGER NOT NULL DEFAULT 0,
 admission_judged_count INTEGER NOT NULL DEFAULT 0,
 admission_judge_failures INTEGER NOT NULL DEFAULT 0,
 admission_judge_latency_ms INTEGER NOT NULL DEFAULT 0,
 admission_rule_count INTEGER NOT NULL DEFAULT 0,
 admission_trimmed_count INTEGER NOT NULL DEFAULT 0,
 admission_deferred_count INTEGER NOT NULL DEFAULT 0,
 admission_missed_count INTEGER NOT NULL DEFAULT 0,
 input_token_count INTEGER,
 output_token_count INTEGER,
 cache_hit_rate REAL,
 readback_miss_rate REAL,
 anchor_input_tokens INTEGER,
 anchor_output_tokens INTEGER,
 builds_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(builds_json) AND json_type(builds_json)='array'),
 request_contexts_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(request_contexts_json) AND json_type(request_contexts_json)='array')
);
CREATE INDEX perception_traces_session_time ON perception_traces(session_id,created_at DESC);
CREATE INDEX perception_traces_time ON perception_traces(created_at DESC);
