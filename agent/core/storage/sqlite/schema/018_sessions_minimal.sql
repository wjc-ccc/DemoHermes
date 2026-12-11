-- 会话只留路由、当前槽、归属和排序。Anchor 与准入定案各自落表。
CREATE TABLE session_anchors (
 session_id TEXT PRIMARY KEY REFERENCES sessions(session_id),
 anchor_id TEXT NOT NULL CHECK(length(anchor_id)>0),
 version INTEGER NOT NULL CHECK(version=2),
 covered_start_seq INTEGER NOT NULL CHECK(covered_start_seq>=0),
 covered_end_seq INTEGER NOT NULL CHECK(covered_end_seq>=0),
 covered_start_message_id TEXT NOT NULL CHECK(length(covered_start_message_id)>0),
 covered_end_message_id TEXT NOT NULL CHECK(length(covered_end_message_id)>0),
 covered_turn_count INTEGER NOT NULL CHECK(covered_turn_count>=1),
 source_digest TEXT NOT NULL CHECK(length(source_digest)>0),
 facts_json TEXT NOT NULL CHECK(json_valid(facts_json))
);
CREATE TABLE admission_verdicts (
 session_id TEXT NOT NULL REFERENCES sessions(session_id),
 message_id TEXT NOT NULL CHECK(length(message_id)>0),
 tool_call_id TEXT NOT NULL DEFAULT '',
 action TEXT NOT NULL CHECK(action IN ('keep','trim','defer')),
 score REAL NOT NULL CHECK(score BETWEEN 0 AND 1),
 source TEXT NOT NULL CHECK(source IN ('rule','judge','prior')),
 reason TEXT NOT NULL DEFAULT '',
 kind TEXT,
 still_needed REAL,
 missed INTEGER NOT NULL DEFAULT 0 CHECK(missed IN (0,1)),
 PRIMARY KEY(session_id,message_id)
);
INSERT INTO session_anchors (
 session_id,anchor_id,version,covered_start_seq,covered_end_seq,covered_start_message_id,
 covered_end_message_id,covered_turn_count,source_digest,facts_json
)
SELECT session_id,
 json_extract(session_json,'$.context_anchor.anchor_id'),
 json_extract(session_json,'$.context_anchor.version'),
 json_extract(session_json,'$.context_anchor.covered_start_seq'),
 json_extract(session_json,'$.context_anchor.covered_end_seq'),
 json_extract(session_json,'$.context_anchor.covered_start_message_id'),
 json_extract(session_json,'$.context_anchor.covered_end_message_id'),
 json_extract(session_json,'$.context_anchor.covered_turn_count'),
 json_extract(session_json,'$.context_anchor.source_digest'),
 json_object(
  'intent',json(IFNULL(json_extract(session_json,'$.context_anchor.intent'),'[]')),
  'changes',json(IFNULL(json_extract(session_json,'$.context_anchor.changes'),'[]')),
  'decisions',json(IFNULL(json_extract(session_json,'$.context_anchor.decisions'),'[]')),
  'next_steps',json(IFNULL(json_extract(session_json,'$.context_anchor.next_steps'),'[]')),
  'excluded',json(IFNULL(json_extract(session_json,'$.context_anchor.excluded'),'[]'))
 )
FROM sessions
WHERE json_type(session_json,'$.context_anchor')='object'
 AND json_extract(session_json,'$.context_anchor.session_id')=session_id
 AND json_extract(session_json,'$.context_anchor.version')=2
 AND typeof(json_extract(session_json,'$.context_anchor.anchor_id'))='text'
 AND length(json_extract(session_json,'$.context_anchor.anchor_id'))>0
 AND json_extract(session_json,'$.context_anchor.covered_start_seq')>=0
 AND json_extract(session_json,'$.context_anchor.covered_end_seq')>=0
 AND typeof(json_extract(session_json,'$.context_anchor.covered_start_message_id'))='text'
 AND length(json_extract(session_json,'$.context_anchor.covered_start_message_id'))>0
 AND typeof(json_extract(session_json,'$.context_anchor.covered_end_message_id'))='text'
 AND length(json_extract(session_json,'$.context_anchor.covered_end_message_id'))>0
 AND json_extract(session_json,'$.context_anchor.covered_turn_count')>=1
 AND typeof(json_extract(session_json,'$.context_anchor.source_digest'))='text'
 AND length(json_extract(session_json,'$.context_anchor.source_digest'))>0
 AND IFNULL(json_type(session_json,'$.context_anchor.intent'),'array')='array'
 AND IFNULL(json_type(session_json,'$.context_anchor.changes'),'array')='array'
 AND IFNULL(json_type(session_json,'$.context_anchor.decisions'),'array')='array'
 AND IFNULL(json_type(session_json,'$.context_anchor.next_steps'),'array')='array'
 AND IFNULL(json_type(session_json,'$.context_anchor.excluded'),'array')='array';
INSERT INTO admission_verdicts (
 session_id,message_id,tool_call_id,action,score,source,reason,kind,still_needed,missed
)
SELECT s.session_id,j.key,
 IFNULL(json_extract(j.value,'$.tool_call_id'),''),
 IFNULL(json_extract(j.value,'$.action'),'keep'),
 IFNULL(json_extract(j.value,'$.score'),1.0),
 IFNULL(json_extract(j.value,'$.source'),'prior'),
 IFNULL(json_extract(j.value,'$.reason'),''),
 json_extract(j.value,'$.kind'),
 json_extract(j.value,'$.still_needed'),
 CASE WHEN json_extract(j.value,'$.missed') IN (1,'true') THEN 1 ELSE 0 END
FROM sessions s, json_each(
 CASE WHEN json_type(s.session_json,'$.context_verdicts')='object'
      THEN json_extract(s.session_json,'$.context_verdicts') ELSE '{}' END
) j
WHERE json_type(j.value)='object'
 AND length(j.key)>0
 AND IFNULL(json_extract(j.value,'$.action'),'keep') IN ('keep','trim','defer')
 AND IFNULL(json_extract(j.value,'$.source'),'prior') IN ('rule','judge','prior')
 AND IFNULL(json_extract(j.value,'$.score'),1.0) BETWEEN 0 AND 1
 AND (json_extract(j.value,'$.message_id') IS NULL OR json_extract(j.value,'$.message_id')=j.key);
UPDATE sessions SET session_json=json_remove(session_json,'$.context_anchor','$.context_verdicts');
ALTER TABLE sessions DROP COLUMN scope_kind;
ALTER TABLE sessions DROP COLUMN organization_id;
ALTER TABLE sessions DROP COLUMN tenant_id;
ALTER TABLE sessions DROP COLUMN user_id;
ALTER TABLE sessions DROP COLUMN project_id;
ALTER TABLE sessions DROP COLUMN status;
ALTER TABLE sessions DROP COLUMN author_id;
ALTER TABLE sessions DROP COLUMN created_at;
ALTER TABLE sessions DROP COLUMN updated_at;
