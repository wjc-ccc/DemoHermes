# 数据库字段契约与首批清理

日期：2026-10-18，Memory字段已按最小协议重构。此表按当前生产写入/读取链路整理。开发库已备份重建并发布五个题库版本；完整真实模型评测仍在修补复跑。

| 内容 | 产生位置 | 保存位置 | 实际消费者/验证 |
|---|---|---|---|
| 会话路由、归属、生命周期和 Anchor/准入状态 | Gateway、Session、Perception | sessions 查询列与 session_json | SessionStore 恢复、会话列表、Scope 检索 |
| 完整消息、附件 ContentPart、顺序、角色和来源 metadata | building_messages、Session | messages 查询列与 message_json | 会话重启恢复、原文检索、证据校验、Debug |
| 轮次成功/失败/中断、时间和完整错误 | AgentLoop、Gateway | turns.finished_at/error_text/turn_json | 轮次详情、Memory 调度、失败轮次回归 |
| 本轮环境快照 | EnvironmentSnapshot | turns.environment_json | 轮次 Debug 和环境读回 |
| 每次 Perception 构建、实际请求消息/工具、准入投影和读回 | PerceptionTrace、AgentLoop | turn_json.perception_trace.builds | 完整迭代恢复、模型请求对照、Trace 统计 |
| 每次主模型尝试的原始 usage、时间、错误、结束原因和返回模型标识 | 模型 Adapter、AgentLoop | builds.model_calls | 用量聚合、重试定位和重启恢复；缺失用量 NULL |
| Anchor 辅助调用与失败用量 | ModelAnchorBuilder | builds.auxiliary_calls | 模型调用录制与 Trace 对照、累计开销 |
| 工具原始参数与解析参数 | 模型 Adapter、ToolDispatch | tool_calls.arguments_text / arguments_json | 命令或参数文本、按键读取和工具执行 |
| 工具持久事实 ID 与模型协议 ID | ToolHandler、ToolDispatch | tool_calls.tool_call_id；tool_calls.provider_tool_call_id | SQL 原文读回、工具协议配对、重复 ID 回归 |
| 工具结构化结果、文本结果、错误和耗时 | 工具、ToolDispatch | tool_calls.result_json / result_text / error_text / duration_ms | 机器字段读取、文本回注、原文检索和 Debug |
| Action 效果/发布状态、尝试和待提交修改 | Action、ToolDispatch | Action 账本；tool_calls.effect_state | 幂等、恢复、正常轮次原子提交和状态核验 |
| 卡片业务正文、来源引用、状态及五项统计 | Extractor、Validator、Committer、Reflection | memory_cards 的16个最小字段 | BM25、主动读卡、更正、身份与版本隔离 |
| 固定提取来源和反思判定 | Scheduler、MemoryJobs、Worker | memory_jobs 的13个最小字段 | 租约、有限重试、曝光幂等与反馈累计 |
| 轮次是否待安排 | Turn 提交、Scheduler | turns.memory_pending | 5轮或空闲60秒调度；旧历史默认0 |
| Memory 加载、召回选择、实际注入和后台执行决定 | Loader、AgentLoop、Worker、Committer、Reflection | memory_trace_events 平铺列 | 通过来源/任务 ID 联查业务；全部候选来自同一次召回，后台 API 用量只记一次 |
| 文档用户、范围、类型、路径、指纹和装载时间 | DocumentRegistry | memory_documents | 注册文档检索、指纹检查和调试；不保存正文 |
| 各文档的内容历史、修改来源及原因 | MarkdownDocuments | memory_document_versions | document_id 外键关联文档；独立修订、读回及恢复 |
| 评测内容版本、问题契约版本与内容哈希 | EvalDataset、SqliteEvalStore | eval_datasets/cases/questions | 同版异内容拒绝、按版本读回、历史前缀校验 |
| 实际回答、实现版本、问题指纹和语义复核历史 | 评测运行入口 | eval_runs/results | 回答不能改写、结果绑定已发布问题；逐题隔离运行及失败复跑 |

SQL 中有消费者的查询列和完整领域 JSON 都保留：前者支持筛选/关联/索引，后者支持完整恢复和审计。

## 首批变更

2026-10-19：`020_canonical_field_names` 统一卡片、任务、文档、事件和审计主键为 `card_id/job_id/document_id/event_id/audit_id`，事件父引用为 `parent_event_id`。前端列名直接采用数据库/API 字段，不再使用中文别名。迁移保留数据及引用，详见 [字段命名契约](../field-naming.md)。

2026-10-19：`019_memory_documents` 将文档登记改名并精简为 `id/scope_key/user_id/type/path/content_hash/last_loaded_at`。版本表使用 `document_id + revision`，保存各 Markdown 的历史正文。详见 [文档登记与版本历史](../memory-documents.md)。以下为前期迁移记录。

- context_documents 删除 revision_ref：生产登记没有写入或读取。
- context_documents 删除 tokenizer_name：生产始终登记 unknown，没有实际读取消费者。
- Session.message_count 删除独立状态，从消息列表派生；数据库会话列表使用 SQL COUNT。
- 核心 payload_json 分别改为 session_json、turn_json、message_json；tool_call_json 已拆成独立列后删除。评测使用 dataset_json、case_json、question_json。
- turns.completed_at 改为 finished_at；完整错误字符串 error_code 改为 error_text。
- ToolCall.durations_ms/tool_call_result 改为 duration_ms/result_data，旧数据字段仅在解析入口兼容。
- 评测表统一为 eval_*；问题内容版本随 dataset_version 发布，另存 question_schema_version，未增加独立问题内容版本。
- input_token_count/output_token_count 属于应保存但原来未写入的字段，现已补齐写入，保留 NULL 的准确含义。

迁移通过010_storage_contract执行，001–009已有迁移文件不改写。开发库已重建，备份为data/agent.pre_long_repair.20261011-034339.db；新库包含91个场景、140道问题，已导入已完成的评测结果。

长对话存储审计入口：`python scripts/audit_long_dialogue_storage.py <运行目录>`。逐题对照冻结的历史前缀、数据库消息原文、完整工具文本/结构化结果/状态、实际 Trace 和 usage 列；报告保存为该运行目录的 `storage-audit.json`。


2026-10-19：Perception trace v2 仅保留按迭代的构建/准入/压缩质量指标及真实 API usage，不复制 messages、schema、records、顶层 metrics 或空 P3 统计。`Session.latest_model_usage` 是压缩触发所读的主模型状态，原始 usage 缺失保持未知，API 终局失败清空。前端 `/observe/:module` 统一表与 trace，后端目录提供模块、表序和字段分组。旧版 trace 清理使用 SQLite backup（含 WAL）后仅置空该字段，保留其他事实。
