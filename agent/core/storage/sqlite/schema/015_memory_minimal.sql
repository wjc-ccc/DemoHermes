-- 卡片协议显式重建；原始会话、工具、手册和共享观测不变。
DROP TABLE memory_card_decisions;
DROP TABLE memory_conflicts;
DROP TABLE memory_card_versions;
DROP TABLE memory_terms;
DROP TABLE memory_evidence;
DROP TABLE memory_experiences;
DROP TABLE memory_review_turns;
DROP TABLE memory_cards;
DROP TABLE jobs;
CREATE TABLE memory_cards (
 id TEXT PRIMARY KEY, scope_key TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('profile','stable_preference','ongoing_fact','reusable_experience')),
 slot_key TEXT, payload_json TEXT NOT NULL CHECK(json_valid(payload_json)),
 keywords_json TEXT NOT NULL CHECK(json_valid(keywords_json)),
 source_refs_json TEXT NOT NULL CHECK(json_valid(source_refs_json)),
 status TEXT NOT NULL CHECK(status IN ('active','disabled','superseded','deleted')),
 revision INTEGER NOT NULL CHECK(revision>=1), updated_at INTEGER NOT NULL,
 used_count INTEGER NOT NULL DEFAULT 0 CHECK(used_count>=0),
 judge_count INTEGER NOT NULL DEFAULT 0 CHECK(judge_count>=0 AND judge_count<=used_count),
 effective_count INTEGER NOT NULL DEFAULT 0 CHECK(effective_count>=0 AND effective_count<=judge_count),
 helpful_count INTEGER NOT NULL DEFAULT 0 CHECK(helpful_count>=0 AND helpful_count<=effective_count),
 harmful_count INTEGER NOT NULL DEFAULT 0 CHECK(harmful_count>=0 AND helpful_count+harmful_count<=effective_count),
 embedding_json TEXT CHECK(embedding_json IS NULL OR json_valid(embedding_json)),
 CHECK((kind='reusable_experience' AND slot_key IS NULL) OR (kind<>'reusable_experience' AND slot_key IS NOT NULL))
);
CREATE INDEX idx_memory_cards_scope ON memory_cards(scope_key,status,kind);
CREATE UNIQUE INDEX uq_memory_active_slot ON memory_cards(scope_key,slot_key) WHERE status='active' AND slot_key IS NOT NULL;
CREATE TABLE memory_jobs (
 id TEXT PRIMARY KEY, scope_key TEXT NOT NULL,
 job_type TEXT NOT NULL CHECK(job_type IN ('extract','reflection')),
 status TEXT NOT NULL CHECK(status IN ('pending','running','completed','failed')),
 input_json TEXT NOT NULL CHECK(json_valid(input_json)), result_json TEXT CHECK(result_json IS NULL OR json_valid(result_json)),
 attempt_count INTEGER NOT NULL DEFAULT 0, available_at INTEGER NOT NULL,
 claim_token TEXT, lease_expires_at INTEGER, created_at INTEGER NOT NULL, completed_at INTEGER, last_error TEXT
);
CREATE INDEX idx_memory_jobs_ready ON memory_jobs(job_type,status,available_at);
CREATE INDEX idx_memory_jobs_scope ON memory_jobs(scope_key,job_type,status);
ALTER TABLE turns ADD COLUMN memory_pending INTEGER NOT NULL DEFAULT 0 CHECK(memory_pending IN (0,1));
CREATE INDEX idx_memory_pending_turns ON turns(memory_pending,created_at);
