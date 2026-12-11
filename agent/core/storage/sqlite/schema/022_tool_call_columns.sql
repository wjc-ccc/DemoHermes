-- 删掉仍带 tool_call_json / trajectory_id 的旧工具表，换成独立列。不回填历史行。
DROP TABLE tool_calls;
CREATE TABLE tool_calls (
 tool_call_id TEXT PRIMARY KEY,
 session_id TEXT NOT NULL REFERENCES sessions(session_id),
 turn_id TEXT REFERENCES turns(turn_id),
 tool_name TEXT NOT NULL,
 status TEXT NOT NULL,
 created_at INTEGER NOT NULL,
 provider_tool_call_id TEXT,
 assistant_message_id TEXT,
 iteration INTEGER,
 readback_reference TEXT,
 arguments_text TEXT NOT NULL DEFAULT '',
 result_text TEXT,
 reasoning_text TEXT NOT NULL DEFAULT '',
 error_text TEXT,
 effect_state TEXT,
 finished_at INTEGER,
 duration_ms INTEGER NOT NULL DEFAULT 0,
 arguments_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(arguments_json)),
 result_json TEXT CHECK(result_json IS NULL OR json_valid(result_json))
);
CREATE INDEX idx_tools_turn ON tool_calls(turn_id, created_at);
