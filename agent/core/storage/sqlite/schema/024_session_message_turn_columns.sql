-- session/message/turn 的整包 JSON 拆成同名列；感知 trace 拆成按 iteration、按模型调用的两张表。
ALTER TABLE sessions ADD COLUMN organization_id TEXT;
ALTER TABLE sessions ADD COLUMN tenant_id TEXT;
ALTER TABLE sessions ADD COLUMN user_id TEXT;
ALTER TABLE sessions ADD COLUMN project_id TEXT;
ALTER TABLE sessions ADD COLUMN author_id TEXT NOT NULL DEFAULT '';
ALTER TABLE sessions ADD COLUMN status TEXT NOT NULL DEFAULT 'active';
ALTER TABLE sessions ADD COLUMN created_at INTEGER NOT NULL DEFAULT 0;
ALTER TABLE sessions ADD COLUMN updated_at INTEGER NOT NULL DEFAULT 0;
ALTER TABLE sessions ADD COLUMN last_input_tokens INTEGER;

UPDATE sessions SET
 author_id=coalesce(json_extract(session_json,'$.author_id'),''),
 status=coalesce(json_extract(session_json,'$.status'),'active'),
 created_at=coalesce(CAST(json_extract(session_json,'$.created_at')*1000 AS INTEGER),last_active_at),
 updated_at=coalesce(CAST(json_extract(session_json,'$.updated_at')*1000 AS INTEGER),last_active_at),
 last_input_tokens=coalesce(
   json_extract(session_json,'$.latest_model_usage.usage.prompt_tokens'),
   json_extract(session_json,'$.latest_model_usage.usage.input_tokens')
   +coalesce(json_extract(session_json,'$.latest_model_usage.usage.cache_read_input_tokens'),0)
   +coalesce(json_extract(session_json,'$.latest_model_usage.usage.cache_creation_input_tokens'),0));

UPDATE sessions SET
 organization_id=(SELECT json_extract(t.turn_json,'$.scope.organization_id') FROM turns t WHERE t.session_id=sessions.session_id ORDER BY t.sequence_no LIMIT 1),
 tenant_id=(SELECT json_extract(t.turn_json,'$.scope.tenant_id') FROM turns t WHERE t.session_id=sessions.session_id ORDER BY t.sequence_no LIMIT 1),
 user_id=(SELECT json_extract(t.turn_json,'$.scope.user_id') FROM turns t WHERE t.session_id=sessions.session_id ORDER BY t.sequence_no LIMIT 1),
 project_id=(SELECT json_extract(t.turn_json,'$.scope.project_id') FROM turns t WHERE t.session_id=sessions.session_id ORDER BY t.sequence_no LIMIT 1);

ALTER TABLE messages ADD COLUMN author_id TEXT NOT NULL DEFAULT '';
ALTER TABLE messages ADD COLUMN status TEXT NOT NULL DEFAULT 'completed';
ALTER TABLE messages ADD COLUMN iteration INTEGER;
ALTER TABLE messages ADD COLUMN finish_reason TEXT;
ALTER TABLE messages ADD COLUMN tool_call_id TEXT;

UPDATE messages SET
 author_id=coalesce(json_extract(message_json,'$.author_id'),''),
 status=coalesce(json_extract(message_json,'$.status'),'completed'),
 iteration=json_extract(message_json,'$.metadata.iteration'),
 finish_reason=json_extract(message_json,'$.metadata.finish_reason'),
 tool_call_id=CASE WHEN role='tool' THEN json_extract(message_json,'$.tool_call_ids[0]') END,
 source_type=CASE WHEN json_extract(message_json,'$.metadata.source_type')='system_injected'
                  THEN 'system_injected' ELSE source_type END;

-- 022 重建 tool_calls 时没有回填；协议回注所需的调用 id、名称和参数只剩在消息 JSON 里，删列前补回。
INSERT INTO tool_calls (tool_call_id,session_id,turn_id,tool_name,status,created_at,provider_tool_call_id,
                        arguments_text,result_text,finished_at,arguments_json)
SELECT m.tool_call_id,m.session_id,m.turn_id,coalesce(json_extract(m.message_json,'$.metadata.tool_name'),''),
       CASE WHEN m.content_text LIKE '工具执行失败%' THEN 'error' ELSE 'success' END,
       m.created_at,json_extract(m.message_json,'$.metadata.tool_call_id'),
       coalesce(json_extract(r.value,'$.arguments_raw'),''),m.content_text,m.created_at,
       CASE WHEN json_valid(json_extract(r.value,'$.arguments_raw'))
                 AND json_type(json_extract(r.value,'$.arguments_raw'))='object'
            THEN json(json_extract(r.value,'$.arguments_raw')) ELSE '{}' END
FROM messages m
LEFT JOIN messages a ON a.session_id=m.session_id AND a.role='assistant'
     AND a.seq_id=(SELECT max(x.seq_id) FROM messages x WHERE x.session_id=m.session_id AND x.role='assistant' AND x.seq_id<m.seq_id)
LEFT JOIN json_each(a.message_json,'$.metadata.tool_calls') r
     ON json_extract(r.value,'$.id')=json_extract(m.message_json,'$.metadata.tool_call_id')
WHERE m.role='tool' AND m.tool_call_id IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM tool_calls c WHERE c.tool_call_id=m.tool_call_id);

CREATE TABLE message_attachments (
 message_id TEXT NOT NULL REFERENCES messages(message_id),
 ordinal INTEGER NOT NULL,
 type TEXT NOT NULL,
 path TEXT,
 file_name TEXT,
 mime_type TEXT,
 size_bytes INTEGER,
 PRIMARY KEY(message_id,ordinal)
);
INSERT INTO message_attachments (message_id,ordinal,type,path,file_name,mime_type,size_bytes)
SELECT m.message_id,
       row_number() OVER (PARTITION BY m.message_id ORDER BY CAST(p.key AS INTEGER))-1,
       json_extract(p.value,'$.type'),json_extract(p.value,'$.path'),json_extract(p.value,'$.file_name'),
       json_extract(p.value,'$.mime_type'),json_extract(p.value,'$.size_bytes')
FROM messages m, json_each(m.message_json,'$.content') p
WHERE json_extract(p.value,'$.type')<>'text';

ALTER TABLE turns ADD COLUMN user_message_id TEXT NOT NULL DEFAULT '';
UPDATE turns SET user_message_id=coalesce(json_extract(turn_json,'$.user_message_id'),'');

CREATE TABLE perception_builds (
 turn_id TEXT NOT NULL REFERENCES turns(turn_id),
 iteration INTEGER NOT NULL CHECK(iteration>=1),
 status TEXT NOT NULL CHECK(status IN ('built','failed')),
 error_text TEXT,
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
 PRIMARY KEY(turn_id,iteration)
);
INSERT INTO perception_builds
SELECT t.turn_id,json_extract(b.value,'$.iteration'),coalesce(json_extract(b.value,'$.status'),'built'),
       json_extract(b.value,'$.error'),
       coalesce(json_extract(b.value,'$.metrics.build_duration_ms'),0),
       json_extract(b.value,'$.metrics.trigger_input_tokens'),
       json_extract(b.value,'$.metrics.compression_trigger_tokens'),
       coalesce(json_extract(b.value,'$.metrics.admission_projected_count'),0),
       coalesce(json_extract(b.value,'$.metrics.protected_error_missing_count'),0),
       coalesce(json_extract(b.value,'$.metrics.anchor_status'),'not_needed'),
       coalesce(json_extract(b.value,'$.metrics.anchor_covered_turns'),0),
       coalesce(json_extract(b.value,'$.metrics.anchor_builder_attempts'),0),
       json_extract(b.value,'$.metrics.anchor_error_code'),
       coalesce(json_extract(b.value,'$.metrics.admission_mode'),'off'),
       coalesce(json_extract(b.value,'$.metrics.admission_candidates'),0),
       coalesce(json_extract(b.value,'$.metrics.admission_judged_count'),0),
       coalesce(json_extract(b.value,'$.metrics.admission_judge_failures'),0),
       coalesce(json_extract(b.value,'$.metrics.admission_judge_latency_ms'),0),
       coalesce(json_extract(b.value,'$.metrics.admission_rule_count'),0),
       coalesce(json_extract(b.value,'$.metrics.admission_trimmed_count'),0),
       coalesce(json_extract(b.value,'$.metrics.admission_deferred_count'),0),
       coalesce(json_extract(b.value,'$.metrics.admission_missed_count'),0)
FROM turns t, json_each(t.turn_json,'$.perception_trace.builds') b;

CREATE TABLE perception_model_calls (
 turn_id TEXT NOT NULL,
 iteration INTEGER NOT NULL,
 purpose TEXT NOT NULL,
 attempt INTEGER NOT NULL CHECK(attempt>=1),
 provider TEXT,
 model TEXT,
 duration_ms INTEGER NOT NULL DEFAULT 0,
 finish_reason TEXT,
 error_text TEXT,
 input_token_count INTEGER,
 output_token_count INTEGER,
 cached_input_tokens INTEGER,
 PRIMARY KEY(turn_id,iteration,purpose,attempt),
 FOREIGN KEY(turn_id,iteration) REFERENCES perception_builds(turn_id,iteration)
);
INSERT OR IGNORE INTO perception_model_calls
SELECT t.turn_id,json_extract(b.value,'$.iteration'),coalesce(json_extract(c.value,'$.purpose'),'main'),
       json_extract(c.value,'$.attempt'),json_extract(c.value,'$.provider'),json_extract(c.value,'$.model'),
       coalesce(json_extract(c.value,'$.duration_ms'),0),json_extract(c.value,'$.finish_reason'),
       json_extract(c.value,'$.error'),
       coalesce(json_extract(c.value,'$.usage.prompt_tokens'),
                json_extract(c.value,'$.usage.input_tokens')
                +coalesce(json_extract(c.value,'$.usage.cache_read_input_tokens'),0)
                +coalesce(json_extract(c.value,'$.usage.cache_creation_input_tokens'),0)),
       coalesce(json_extract(c.value,'$.usage.completion_tokens'),json_extract(c.value,'$.usage.output_tokens')),
       coalesce(json_extract(c.value,'$.usage.prompt_cache_hit_tokens'),
                json_extract(c.value,'$.usage.cache_read_input_tokens'),
                json_extract(c.value,'$.usage.prompt_tokens_details.cached_tokens'),
                json_extract(c.value,'$.usage.input_tokens_details.cached_tokens'))
FROM turns t, json_each(t.turn_json,'$.perception_trace.builds') b, json_each(b.value,'$.calls') c;

DROP INDEX idx_memory_pending_turns;
CREATE INDEX idx_memory_pending_turns ON turns(memory_pending,finished_at);
ALTER TABLE turns DROP COLUMN created_at;
ALTER TABLE turns DROP COLUMN turn_json;
ALTER TABLE messages DROP COLUMN message_json;
ALTER TABLE sessions DROP COLUMN session_json;
ALTER TABLE tool_calls DROP COLUMN reasoning_text;
