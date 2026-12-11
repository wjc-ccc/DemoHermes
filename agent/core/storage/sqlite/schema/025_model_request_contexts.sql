-- Request evidence is captured before turn commit, including failed attempts.
-- No FK to turns: a failed/aborted turn commit must not discard an attempted request.
CREATE TABLE model_request_contexts (
 turn_id TEXT NOT NULL,
 iteration INTEGER NOT NULL CHECK(iteration>=1),
 purpose TEXT NOT NULL,
 attempt INTEGER NOT NULL CHECK(attempt>=1),
 provider TEXT,
 model TEXT,
 started_at INTEGER NOT NULL,
 finished_at INTEGER NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('succeeded','failed')),
 error_text TEXT,
 format TEXT NOT NULL,
 payload_json TEXT NOT NULL CHECK(json_valid(payload_json)),
 PRIMARY KEY(turn_id,iteration,purpose,attempt)
);
