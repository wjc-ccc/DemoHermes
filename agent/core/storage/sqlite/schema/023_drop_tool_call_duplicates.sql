-- 助手消息自己的 message_id、tool_call_ids 和 metadata.iteration 已经能对上这次调用。
ALTER TABLE tool_calls DROP COLUMN assistant_message_id;
ALTER TABLE tool_calls DROP COLUMN iteration;
