-- 参数只留 arguments_json。没有 command 时 arguments_text 是同一份 JSON；有 command 时也只是其中的一个字段。
ALTER TABLE tool_calls DROP COLUMN arguments_text;
