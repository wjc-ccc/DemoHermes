# 数据字段命名契约

数据库列、查询结果、前端表头及字段详情使用同一个英文 `snake_case` 名称。前端不再维护一套中文列名，也不把不同对象的主键统一显示成“事件 ID”。中文说明可作为字段解释，不替代字段名称。

## 通用规则

- 归属范围固定使用 `scope_key`，入口路由使用 `session_key`，两者含义不同。
- 对象标识固定使用 `<object>_id`。同一对象的主键和关联字段同名，例如 `memory_documents.document_id` 与 `memory_document_versions.document_id`。
- 消息、会话、回合及工具调用分别为 `message_id`、`session_id`、`turn_id`、`tool_call_id`。
- 关联的父事件使用 `parent_event_id`；Memory 执行步骤使用 `parent_step_id`，不使用模糊的 `parent_id`。
- 内容指纹为 `content_hash`；时间查询列使用 `_at`，时长字段带单位，例如 `duration_ms`。
- 字段名不做显示层翻译、大小写转换或空格替换，筛选器与单元格详情也直接使用该字段名。

## 统一后的主键

| 表 | 原主键列 | 当前主键列 |
| --- | --- | --- |
| memory_cards | id | card_id |
| memory_jobs | id | job_id |
| memory_documents | id | document_id |
| memory_traces | 新建 | trace_id |
| memory_runs | 新建 | run_id |
| memory_trace_run_links | 新建 | trace_id + run_id |
| audit_events | id | audit_id |

Memory 卡片的类型、检索结果、编辑参数和提交回执同样使用 `card_id`，不再将同一卡片在工具和存储之间混称为 `item_id`。任务使用 `job_id`，轮次 Trace 与执行分别使用 `trace_id`、`run_id`，内部步骤使用 `step_id`，工具事实使用 `tool_call_id`、`tool_name`。

## 迁移及兼容

`020_canonical_field_names` 仅重命名列。原 ID 值、正文、版本、来源引用和索引保留，SQLite 同步更新文档版本外键的目标列。历史 migration 不改写。

旧卡片/修改载荷中的 `item_id` 可在类型入口读取；新的序列化输出只产生规范名称。Memory 的旧事件表在 `021_memory_execution_traces` 一致备份后删除，不保留旧事件类型入口。外部模型协议及 API 原始 usage 按提供商原始格式保存。

新增字段应先核对已有概念，复用既有名称。结构测试覆盖全部内置表和 Action 表，检查英文 `snake_case`、对象主键命名、迁移后数据及外键完整性。
