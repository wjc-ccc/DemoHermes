# Prompt

提示词是策略数据，定义于 `agent/types/prompt.py` 的 `PromptConfig`。`agent/core/prompt/renderers.py` 继续负责把 Anchor、提取来源、卡片和工具结果渲染成文本；它不保存另一份提示词，也不执行模型请求。

`RuntimeConfig.prompt_config` 注入同一份结构给 Perception、Anchor Adapter、MemoryExtractor、CronScheduler 和 Gateway。未传配置时直接构造 `PromptConfig()`；旧的 `systemPrompt.py`、`anchorExtraction.py`、`memoryCardExtraction.py`、`wake.py` 已迁移，不保留包装入口。

| 字段 | 加载位置 | 用途 |
| --- | --- | --- |
| `system_prompt` | `PerceptionBuilder._load_nonhistory` | 主模型的第一条 system 消息 |
| `anchor_prompt` | `ModelAnchorBuilder._call_model` | Anchor 提取、合并或压缩的系统说明 |
| `memory_extraction_prompt` | `MemoryExtractor.extract_batch` | 长期记忆提取说明，`{max_keywords}` 来自实际 `MemoryValidationConfig.max_keywords` |
| `cron_prompt` | `CronScheduler._fire` | 定时任务独立会话的 ephemeral 说明 |
| `mail_prompt_template` | `CronScheduler._fire` | 邮件通知的 ephemeral 说明；由 `mail_prompt` 属性替换 `{silent_reply}` |
| `silent_reply` | `Gateway._outbound_dispatch_loop` | 与模型回复去除空白后的正文比较，相等时跳过渠道投递 |

业务来源和工具正文通过 renderers 进入 user / tool 消息。来源身份、完整性校验、权限和持久化合同由各自模块强制执行，不依靠提示词决定。

轮次提交后的环境快照记录实际使用的 `system_prompt` 的 SHA-256。`EnvironmentSnapshotter.capture` 接受 `system_prompt_text`；仅提供 `system_prompt_path` 的独立调用仍可记录文件哈希。这里不保存 API 密钥，也不把哈希当作提示词版本加载器。

模块配置对应表和 Python / JSON 示例见 [流程配置](../../../docs/configuration.md)。
