-- 工具结果只留 result_json。text 是回注模型的正文，原先的 result_text 收进这个键。
UPDATE tool_calls
SET result_json = json_set(
  CASE WHEN json_type(result_json)='object' THEN result_json ELSE '{}' END,
  '$.text',
  coalesce(result_text, '')
);
ALTER TABLE tool_calls DROP COLUMN result_text;
