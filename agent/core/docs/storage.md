# Storage

SQLite 落库层。库文件由 `agent/core/runtime.py` 的 `build_runtime` 打开：`data_root` 取 `RuntimeConfig.data_root`，缺省是 `agent/core/provider.py` 里 `ROOT`（仓库根）下的 `data`，文件名是 `agent.db`。`Database` 会把路径 `resolve`。`connect` 会创建父目录。

SQL 时间列和会话、消息、轮次、工具调用上的时间字段都是 UTC Unix 毫秒。`codec.milliseconds` 把带时区的 `datetime` 或秒级数字收成毫秒；已经是毫秒的值不要再乘 1000。`tool_calls` 的参数和结构化结果分别在 `arguments_json`、`result_json`。`codec.dumps` 给作业和评测结果用：`sort_keys`、禁 `NaN`。会话、消息、轮次和工具调用按同名列读写，不再整包进 JSON。

## 1. 这个模块怎么做

### 数据怎么流动

`build_runtime` 调用 `RuntimeStorage.open`。这是注释标明的唯一建库入口（`runtime_storage.py`）。`open` 先 `connect`，跑 `migrate`，关掉这条迁移连接，再装配各个 Store。之后业务不再自己打开第二套库。

一条用户消息的落库主路径：

1. `Gateway._session_for` 调用 `SqliteSessionStore.get_or_create`，按 `session_key` 找到 `is_current=1` 的会话，没有就插入 `sessions`。
2. `use_memory` 时，`Gateway._run_turn` 先 `MemoryContextLoader.freeze`。这一步读 Markdown 文件，并可能往 `memory_document_versions`、`memory_documents` 写登记。
3. AgentLoop 跑完后，`Gateway._run_turn` 组 `TurnRecord`。感知轨迹留在内存对象里，提交时写入 `perception_traces` 的汇总列与 `builds_json`；完整请求保存在同一行的 `request_contexts_json`。失败轮次同样提交。
4. `SqliteSessionStore.commit_turn` 拿 `Database.write` 的一把写锁和一条 `BEGIN IMMEDIATE`，在同一事务里更新会话、插入轮次、更新本轮 `perception_traces` 记录、插入消息、附件和工具调用。启用 action 时，启动阶段挂上的 hook 也在这条事务里跑。`status='completed'` 的 `memory_edit` 由 `SqliteMemoryCardMutationService.apply` 改卡片。用户消息上的 `memory_exposures`（只在内存，不落库）由 `SqliteMemoryCardDecisions.record_exposure` 写入。`SqliteMemoryReviewScheduler.record_turn` 给完成轮次排队，凑满批次就 `enqueue_job` 一条 `memory.extract`。已有未评判曝光时再入队 `memory.feedback`。
5. 事务提交成功后，`AgentRuntime.on_turn_committed` 才通知记忆后台。`use_memory` 时 `EnvironmentSnapshotter.capture` 再把环境快照写回已存在的 `turns.environment_json`。进程退出时 `AgentRuntime.stop` 调用 `review_scheduler.flush_all`，把还没绑定批次的轮次收成作业。

`/new` 与 `/reset` 走 `close_and_reset`：旧会话 `is_current=0`、`status=completed`，同一 `session_key` 插入新的当前会话，并 `flush_scope(..., trigger_type='reset')`。

读连接是 `file:...?mode=ro`，每次开关，不拿写锁。调试接口和记忆检索走这条路径。写连接由 `Database._write_lock` 串行，提交或回滚后关闭，不跨调用复用。

### 内部逻辑和组成部分

| 文件 | 职责 |
| --- | --- |
| `database.py` | `connect`：`foreign_keys=ON`、`journal_mode=WAL`、`busy_timeout=5000`，注册 SQL 函数 `py_casefold`。`Database.read` / `write` 分只读短连接和立即写事务。 |
| `migrations.py` | 按文件名排序执行 `schema/*.sql`，再执行 `extra_schema_dirs`。版本记在 `schema_migrations(version, checksum, applied_at)`。校验和是 SQL 的 SHA-256；`012_perception_eval_naming` 额外计入 `perception_eval_migration.py` 的字节。已应用文件校验和变了就拒绝启动。库里已有用户表却没有 `001_runtime` 记录时，抛出「旧数据库不受支持；请停服后显式重建为 agent.db」，不自动改旧库。 |
| `codec.py` | 毫秒时钟、`utcnow`、`dumps`。 |
| `errors.py` | `IntegrityError`、`RevisionConflictError`、`LeaseLostError`、`AuditConflictError`（`error_code=audit_conflict`）、`SessionIntegrityError`（`error_code=session_integrity_error`）。同 ID 不同载荷的轮次、消息、工具调用和环境快照会打到 `AuditConflictError`。会话 scope 或 `session_key` 被改、轮次不属于该会话、重开的不是当前会话，打到 `SessionIntegrityError`。 |
| `runtime_storage.py` | 装配 `observe`、`executions`、`jobs`、`review_scheduler`、`card_mutations`、`sessions`、`archive`、`memory`、`card_decisions`、`documents`、`memory_traces`、`audit`、`review_committer`、`evals`。`memory_evals` 与 `evals` 是同一个 `SqliteEvalStore`。 |
| `session_store.py` | 当前会话、轮次原子提交、归档读取。 |
| `execution_store.py` | 轮次、消息、工具调用的插入和按轮读取；环境快照回填。 |
| `job_store.py` | 通用作业的入队、领取、续租、完成、失败、重试、取消。 |
| `audit_store.py` | `audit_events` 追加与最近列表。 |
| `memory_trace_store.py` | 轮次入口、实际执行与共享关联；保存操作内部的历史快照及真实调用证据。 |
| `perception_trace_store.py` | 单轮感知汇总、构建与调用明细、完整请求；一次轮次对应一行。 |
| `catalog.py`、`catalog_metadata.py`、`observe_queries.py` | 只读扫已有文件的表目录和分页。`catalog.py` 不建库、不写 WAL。 |
| `document_registry.py` | `memory_documents` 的路径和指纹。 |
| `markdown_documents.py` | 个人 `MEMORY.md` 的版本行；正文仍在文件里。 |
| `eval_store.py` | 评测题库、运行和结果。`memory_eval_store.py` 只是别名。 |
| `schema/001` 到 `014` | 本模块的结构。编号 `007`–`009` 不在这个目录。 |

记忆侧的 Store 仍由 `RuntimeStorage` 构造，业务规则在 memory 模块。本文件只标写入函数：`memory_store.put_user_memory`、`memory_card_mutation.apply`、`memory_card_decisions`、`memory_review_scheduler`、`memory_review_committer.commit`、`memory_retrieval`（只读）。感知轨迹统一在 `perception_traces`，每个 `turn_id` 一行，包含前端汇总指标、构建与调用明细以及完整请求上下文。`011_perception_naming.sql` 把旧键 `precision_trace` 收成 `perception_trace`。`012` 在外键暂时关闭时重建 `eval_cases`，并由 `perception_eval_migration.migrate_eval_names` 把评测目标名从 precision 改成 perception，然后 `PRAGMA foreign_key_check`。`024_session_message_turn_columns.sql` 把会话、消息、轮次从整包 JSON 收成列，并回填感知数据后删除 `session_json`、`message_json`、`turn_json`；`027` 再把感知构建、调用及完整输入合并为 `perception_traces` 单表，迁移前备份、迁移后删除三张旧表。

`use_action` 为真时，`build_runtime` 把 `agent/core/action/storage/schema` 传进 `extra_schema_dirs`。`007_action_ledger.sql`、`008_action_plan.sql`、`009_action_artifact.sql` 按文件名插进 `006` 和 `010` 之间。`SqliteSessionStore` 不导入 action；`action/bootstrap.py` 用 `attach_action_commit_hook` 把 hook 挂进 `commit_turn`。

包导出：`agent/core/storage/__init__.py` 只有说明；`sqlite/__init__.py` 再导出 `RuntimeStorage` 和若干 Store。

### 什么时候被加载

每次 `build_runtime` 调用 `RuntimeStorage.open`，发生在 Gateway、记忆后台和 cron 启动之前。`AgentRuntime.start` 不再打开数据库。

`open` 末尾 `SqliteMemoryReviewScheduler.bootstrap`：把未完成的 `memory.extract` 作业 `handler_version` 对齐到当前 `MemoryExtractor.version`，并把库里已完成、尚未出现在 `memory_review_turns` 的轮次补上序号。已完成的旧作业不重新执行。

`use_memory` 只决定是否 `MemoryBuilder.build`、是否启动 reviewer、是否创建 `EnvironmentSnapshotter`。`runtime.py` 写明会话事实始终落库。Store、迁移和 `commit_turn` 里的调度器在开关关闭时仍然在。没有 reviewer 时，`memory.extract` 作业会留在 `jobs` 里。

`use_memory` 为真时，`MemoryBuilder` 还会调用 `card_decisions.rebuild_stats`，按当前主模型重算经验卡上的计数字段。

技能目录扫描之后，`SkillRepository(skills_root, db=storage.db).record` 把内容哈希有变化的技能追加进 `skill_versions`。注释写明启动不读这张表，目录文件才是启动事实。

`main.py` 把 `{"agent": runtime.storage.db.path}` 交给 HTTP 的 `observe_databases`。调试目录直接调 `catalog.list_catalog` / `read_table_page`，不经过 `ObserveQueries`。`RuntimeStorage.observe` 是同一套只读查询的进程内包装，当前业务路径没有别的调用。

### 什么时候更新

结构：每次 `open` 跑 `migrate`。`schema_migrations` 已有且校验和一致的文件跳过。DDL 和版本行在同一次提交里写下。`012` 失败会回滚并重新打开外键。

当前结构来自这些文件，后一次迁移覆盖前一次的列名和表名：

- `001_runtime.sql` 建出会话、轮次、消息、工具、当时的工作区表、旧 `memory_items`、`context_documents`、`jobs`、`traces`、`trace_items`、`audit_events`。
- `002_memory_cycle.sql` 给旧记忆加 `category`，建 `memory_review_turns`、`memory_document_versions`。
- `003_manual_sync_and_legacy.sql` 建 `memory_document_sync`、`memory_legacy_proposals`。这两张表在后续迁移里删除。
- `004_atomic_cards.sql` 建 `memory_cards`、`memory_experiences`、`memory_evidence`、`memory_terms`、`memory_card_versions`、`memory_conflicts`，从 `memory_items` 拷数据，然后删除 `memory_legacy_proposals`、`memory_item_versions`、`memory_items`。
- `005_memory_cleanup.sql` 取消未完成的 `memory.manual_sync` / `memory.manual_maintain` 作业，把未完成的 `memory.extract` 标成 `memory-extractor-v3`，把只有手册证据的活动卡改成 `quarantined`。删除 `memory_document_sync`、`goal_contract_versions`、`workspace_items`、`narrative_events`、`session_state_items`、`session_workspaces`，并去掉 `tool_calls.workspace_item_id`、`tool_calls.provenance_json`。
- `006` 建评测题库三表，当时表名带 `memory_eval_` 前缀。
- `010_storage_contract.sql` 重命名会话和轮次列，去掉 `context_documents.revision_ref` 与 `tokenizer_name`，从 `session_json` 删掉 `message_count`，把评测表改名为 `eval_*`，并建 `eval_runs`、`eval_results`。
- `011` 只改 `turns.turn_json` 里的键名。
- `012` 重建 `eval_cases`（`target` 允许 `memory`、`perception`、`combined`）。
- `013_memory_card_decisions.sql` 给 `memory_cards` 加计数字段和 `recall_enabled`，建 `memory_card_decisions`。文件头写明：统计是当前正文代际和主模型的缓存，更新统计不推进卡片 `revision`。
- `014_skill_versions.sql` 建 `skill_versions`。

行数据在各 Store 的写函数里更新，见第 2 节。没有单独的定时迁移任务。

## 2. 什么内容落到数据库

下面是迁移跑完之后仍然存在的表。`004`/`005` 删掉的工作区表、旧 `memory_items`、手册同步表不再存在。`memory_conflicts.id` 是 `AUTOINCREMENT`，SQLite 可能另有内部的 `sqlite_sequence`，目录查询会排除 `sqlite_%`。

`use_action` 为真时，同一库里还有 action 的 13 张表，字段见本节最后一组。本模块的 Store 不写它们。

### 落了哪些内容、字段是什么

时间列均为 INTEGER 毫秒，除非注明可空。带 `CHECK(json_valid(...))` 的列必须是合法 JSON。

#### 会话与执行

**sessions**（`001`，`010` 将 `payload_json` 改为 `session_json`）

`session_id` 主键；`session_key`；`is_current`（0/1，默认 1）；`scope_key`；可空 `organization_id`、`tenant_id`、`user_id`、`project_id`；`channel`；可空 `author_id`；`status`；`created_at`；`updated_at`；`last_active_at`；可空 `last_input_tokens`。部分唯一索引 `uq_sessions_current`：同一个 `session_key` 最多一行 `is_current=1`。`idx_sessions_scope(scope_key, last_active_at)`。`018` 曾删掉身份列并把 `status`、`author_id`、时间放进 `session_json`；`024` 把这些字段收回列，身份取该会话第一轮当时的 scope。消息、工具调用、Anchor 和定案仍在各自的表，消息条数从 `messages` 现算。

**session_anchors**（`018`）

一个 `session_id` 一行，引用 `sessions`。覆盖账本列是 `anchor_id`、`version`（固定 2）、`covered_start_seq`、`covered_end_seq`、`covered_start_message_id`、`covered_end_message_id`、`covered_turn_count`、`source_digest`。`facts_json` 是五槽 `intent`、`changes`、`decisions`、`next_steps`、`excluded`。只保留当前一份，压缩时整行替换。

**admission_verdicts**（`018`）

主键 `(session_id, message_id)`，引用 `sessions`。列是 `tool_call_id`、`action`（`keep`、`trim`、`defer`）、`score`、`source`（`rule`、`judge`、`prior`）、`reason`、可空 `kind`、可空 `still_needed`、`missed`（0/1）。一次提交按该会话的当前映射整表替换。

**turns**（`010` 将 `payload_json`→`turn_json`，`completed_at`→`finished_at`，`error_code`→`error_text`）

`turn_id` 主键；`session_id` 引用 `sessions`；`sequence_no`；`status`（`completed`、`interrupted`、`failed`）；`started_at`；`finished_at`；可空 `input_token_count`、`output_token_count`、`error_text`；可空 `environment_json`；`user_message_id` 引用 `messages`；`memory_pending`。`UNIQUE(session_id, sequence_no)`。`024` 删掉 `created_at` 和 `turn_json`。`environment_json` 是事后写入的环境快照。索引 `idx_memory_pending_turns(memory_pending, finished_at)`。

**messages**（`010` 将 `payload_json` 改为 `message_json`）

`message_id` 主键；`session_id` 引用 `sessions`；可空 `turn_id` 引用 `turns`；`seq_id`；`role`；`content_text`；`source_type`；`author_id`；`status`；可空 `iteration`；可空 `finish_reason`；可空 `tool_call_id`（仅 `role='tool'`，引用 `tool_calls`）；`created_at`。`UNIQUE(session_id, seq_id)`。索引 `idx_messages_turn(turn_id, seq_id)`。`024` 删掉 `message_json`。非文本附件在 `message_attachments`：主键 `(message_id, ordinal)`，`type`、`path`、`file_name`、`mime_type`、`size_bytes`。

**tool_calls**（`010` 曾把 `payload_json` 改为 `tool_call_json`；`022` 拆成独立列后删除 `tool_call_json` 和 `trajectory_id`；`023` 去掉与助手消息重复的 `assistant_message_id`、`iteration`；`005` 去掉 `workspace_item_id`、`provenance_json`）

`tool_call_id` 主键；`session_id` 引用 `sessions`；可空 `turn_id` 引用 `turns`；`tool_name`；`status`；`created_at`；`provider_tool_call_id`；`readback_reference`；`error_text`；`effect_state`；`finished_at`；`duration_ms`；`arguments_json`；`result_json`。`result_json.text` 是回注模型的正文，其余键给程序读取。索引 `idx_tools_turn(turn_id, created_at)`。`024` 删掉 `reasoning_text`。`026` 删掉 `arguments_text`。`028` 删掉 `result_text`，正文收进 `result_json.text`。助手消息和工具调用按顺序对应：工具消息紧跟在发出它的助手消息后面，`messages.tool_call_id` 指向这一行；轮次取该助手消息的 `iteration`。

#### 任务

**jobs**（`001`，列未改名）

`id` 主键；`job_type`；`handler_version`；可空 `session_id`、`turn_id`；`dedupe_key` 唯一；`input_hash`；`input_json`；可空 `result_json`；`status`（`pending`、`running`、`completed`、`retryable_failed`、`terminal_failed`、`cancelled`）；`revision` 默认 1；`attempt_count` 默认 0；可空 `lease_owner`、`lease_token`、`lease_expires_at`；`created_at`、`available_at`；可空 `started_at`、`completed_at`、`last_error`。索引 `idx_jobs_ready(job_type, status, available_at)`。

当前入队的 `job_type` 有 `memory.extract` 和 `memory.feedback`。`005` 把旧的 `memory.manual_sync`、`memory.manual_maintain` 未完成行标成 `cancelled`。

**memory_review_turns**（`002`）

`turn_id` 主键，引用 `turns`；`scope_key`；`ordinal`；可空 `batch_job_id`；`created_at`。`UNIQUE(scope_key, ordinal)`。索引 `idx_memory_review_pending(scope_key, batch_job_id, ordinal)`。一行表示某个用户 scope 里一轮已完成对话在提炼队列中的位置；`batch_job_id` 指向 `jobs.id`。

#### 技能与文档

**skill_versions**（`014`）

主键 `(name, revision)`，`revision>=1`；`source` 为 `user` 或 `system`；`description`；`body`；`content_hash`；`created_at`。`014` 的注释：只用于备份和恢复，启动不读这张表。

**memory_documents**（`019`，原 `context_documents`）

`document_id` 主键；`scope_key`；可空 `user_id`；`type`；`path`；`content_hash`；`last_loaded_at`。`UNIQUE(scope_key,type,path)`。不保存正文；`layer` 从类型派生，归属检查使用 scope，不重复存储组织、租户、项目列及创建/更新时间。旧历史未登记过路径时暂存 NULL，下次读取手册后绑定真实位置。

**memory_document_versions**（`002`，`019` 改为文档外键）

主键 `(document_id,revision)`；`document_id` 外键引用 `memory_documents.document_id`；`content`；`content_hash`；`actor`；`reason`；可空 `source_ref`；`created_at`。各文档独立编号，保存 Policy、Project、User Markdown 的有效内容历史。相同内容重复加载不新增版本。当前个人手册仍在 `{data_root}/memory/{scope.storage_key}/MEMORY.md`。字段和迁移细节见 [Markdown 文档契约](../../../docs/memory-documents.md)。

#### 记忆

卡片本体由 memory 模块决定何时提议、更正或隔离。存储层负责把一次修改写成下面这些行。

**memory_cards**（`004` 的列，加上 `013` 的计数）

`id` 主键；`scope_key`；可空 `organization_id`、`tenant_id`、`user_id`、`project_id`；`kind`（`profile`、`stable_preference`、`ongoing_fact`、`reusable_experience`）；可空 `slot_key`；可空 `title`；`summary`；`content`；`source_type`；`source_ref`；`metadata_json` 默认 `{}`；`status`（`active`、`superseded`、`deleted`、`expired`、`conflicted`、`quarantined`）；`priority` 0–100；`confidence` 0–1；`source_authority`；可空 `valid_from`、`valid_until`；可空 `supersedes_card_id` 自引用；`revision>=1`；`content_hash`；`token_count`；`created_at`、`updated_at`；可空 `last_confirmed_at`。`013` 追加：`used_count`、`judge_count`、`effective_count`、`helpful_count`、`harmful_count`（均默认 0，且 `judge_count<=used_count`、`effective_count<=judge_count`、`helpful_count<=effective_count`、`helpful_count+harmful_count<=effective_count`）；`recall_enabled` 0/1 默认 1。约束：经验卡 `slot_key` 为空，其他种类必须有 `slot_key`。部分唯一索引 `uq_memory_active_slot`：同一 `scope_key + slot_key` 最多一张 `active` 卡。

**memory_experiences**

`card_id` 主键，引用 `memory_cards` 且级联删除；`applicability`、`action`、`outcome`、`limitations`；`outcome_status`（`success`、`failure`、`mixed`、`observed`）。只有 `kind=reusable_experience` 的卡会有这一行。

**memory_evidence**

主键 `(card_id, source_type, source_id)`，`card_id` 级联删除；可空 `source_revision`、`source_path`、`source_hash`、`excerpt`、`observed_at`。索引 `idx_memory_evidence_source(source_type, source_id)`。

**memory_terms**

主键 `(card_id, normalized_term)`，级联删除；`term`；`normalized_term`。索引 `idx_memory_terms_lookup(normalized_term, card_id)`。`normalized_term` 由写入时的 `casefold` 得到；SQL 函数 `py_casefold` 供查询和 `004` 的历史导入使用。

**memory_card_versions**

主键 `(card_id, revision)`；`snapshot_json`；`changed_at`。`snapshot_json` 是当时整张卡的 JSON。

**memory_conflicts**

`id` 自增主键；`scope_key`；`slot_key`；可空 `incumbent_id` 引用 `memory_cards`；`candidate_json`；`reason`；`created_at`。索引 `idx_memory_conflicts_scope(scope_key, slot_key, created_at)`。

**memory_card_decisions**（`013`）

`id` 主键；`scope_key`；`card_id` 引用 `memory_cards`；`card_revision>=1`；`decision_type`（`usage` 或 `merge`）；可空 `turn_id`（`usage` 必须有）；`model_key`；`result_json`；`dedupe_key` 唯一；`created_at`；可空 `judged_at`、`counted_at`。`counted_at` 非空时 `judged_at` 必须已有。部分唯一索引 `uq_memory_card_usage`：同一卡、修订、轮次、模型的 `usage` 一行。索引还有 `idx_memory_card_decisions_pending`、`_model`、`_turn`。

#### 追踪

**memory_traces / memory_runs / memory_trace_run_links**（`021`）

`memory_traces` 一个真实轮次一个入口；`memory_runs` 保存一次实际执行及内部步骤、输入输出与历史快照；关联表支持多个轮次共享一次提取、JEV 或 Embedding 调用。没有事件类别枚举，候选、注入、决定和用量属于对应操作。结构和统计口径见 [Memory Trace](../../../docs/memory-trace.md)。

旧 `memory_trace_events` 在 `021` 迁移前通过 SQLite backup 保存，随后删除，不转换历史 Trace。感知质量与完整请求统一在 `perception_traces`。

**audit_events**

`id` 主键；`actor`；`operation`；`target`；可空 `turn_id`；`scope_key`；`created_at`；`payload_json`。载荷是 `AuditEntry` 的 JSON，`append` 把 `content_preview` 截到 500 字。

**schema_migrations**（`migrations.py` 建表，不在编号 SQL 里）

`version` 主键（SQL 文件名去掉后缀，例如 `001_runtime`）；`checksum`；`applied_at`。

**perception_traces**（`027`）

每个轮次一行，与前端 Perception 列表对应。`trace_id` 主键，`turn_id` 唯一；`session_id`、`created_at`、`status` 和汇总指标均为列。汇总包括构建次数与耗时、准入与压缩指标、主模型 token、缓存命中率、回读漏失率和 Anchor 用量。列表直接读取这些列，不读取完整请求。

`builds_json` 保存按 iteration 排列的构建及每次模型调用（purpose / attempt），保留逐次用量和错误。`request_contexts_json` 保存实际主模型请求快照，包含完整消息、工具定义、协议参数及失败尝试。正文通过上下文详情接口按需读取。请求先更新本轮记录，`commit_turn` 再补齐会话、时间和汇总，不覆盖已有上下文；因此没有指向 turns 的外键，轮次提交失败也保留已发生的请求。

`027` 迁移前用 SQLite backup 备份非空数据库，在同一事务中搬入历史构建、调用与请求，核对数量后移除 `perception_builds`、`perception_model_calls`、`model_request_contexts`。不修改历史迁移文件。

#### 评测

题库版本一旦发布，相同 `(dataset_id, dataset_version)` 的 `content_hash` 不能换成另一份内容（`eval_store.publish` 与 `006` 的文件头）。

**eval_datasets**（`006` 原名 `memory_eval_datasets`，`010` 改名并把 `version`→`dataset_version`、`payload_json`→`dataset_json`）

主键 `(dataset_id, dataset_version)`；`schema_version`；`title`；`description`；`source`；`case_count>0`；`question_count>=0`；`content_hash`；`dataset_json`；`created_at`。`dataset_json` 不含案例列表。

**eval_cases**（`012` 删掉旧表，把 `eval_cases_perception` 改成此名）

主键 `(dataset_id, dataset_version, case_id)`；`ordinal`；`title`；`scenario`；`difficulty`；`content_hash`；`case_json`；`target`（`memory`、`perception`、`combined`，默认 `memory`）。`UNIQUE(dataset_id, dataset_version, ordinal)`。外键指向 `eval_datasets`。`case_json` 不含问题列表。索引名仍是 `idx_memory_eval_cases_scenario`。

**eval_questions**（`006` 原名 `memory_eval_questions`，`010` 改 `payload_json`→`question_json`，并加两列）

主键 `(dataset_id, dataset_version, case_id, question_id)`；`ordinal`；`text`；可空 `asked_at`；`expected_action`；`requires_semantic_review` 0/1；`content_hash`；`question_json`；`question_schema_version` 默认 `1`；可空 `history_end_turn_id`。`UNIQUE(dataset_id, dataset_version, case_id, ordinal)`。外键指向案例。

**eval_runs**（`010`）

`run_id` 主键；`dataset_id`、`dataset_version` 外键指向 `eval_datasets`；`provider`；`model`；`prompt_version`；`extractor_version`；`started_at`；可空 `finished_at`；`run_json`。

**eval_results**（`010`）

主键 `(run_id, case_id, question_id)`，`run_id` 引用 `eval_runs`；`question_schema_version`；`question_hash`；`status`（`passed`、`failed`、`pending`）；`result_json`。索引 `idx_eval_results_status(run_id, status)`。

#### 动作表（仅当迁移加载了 action 的 SQL）

定义在 `agent/core/action/storage/schema/`，不在本模块 Store 里写入。

- `action_items`：`entry_id` 主键，`idempotency_key` 唯一，`scope_key`，`tool_name`，`effect_state`（`not_started`、`started`、`succeeded`、`failed`、`unknown`），`phase`，`publish_state`，`revision`，可空 `resource_ref`，可空 `lease_expires_at`，`created_at`，`updated_at`，`payload_json`。
- `action_attempts`：`attempt_id` 主键，可空 `entry_id`，`tool_call_id`，`tool_name`，`scope_key`，`turn_id`，`admitted` 默认 0，`state`，`created_at`，`payload_json`。
- `action_events`：`event_id` 主键，`entry_id`，`revision`，`event_type`，`created_at`，`payload_json`。
- `action_resource_claims`：主键 `(scope_key, resource_ref)`，`entry_id`，`lease_token`。
- `action_observations`：`observation_id` 主键，`scope_key`，`turn_id`，可空 `step_id`，`resource_ref`，`resource_version`，`attempt_id`，`created_at`；`008` 增加可空 `plan_id`。
- `action_approvals`：`approval_id` 主键，`scope_key`，`tool_name`，`binding_hash`，`actor_id`，`expires_at`，`created_at`。
- `action_contracts`：主键 `(scope_key, turn_id, tool_name)`，`contract_hash`，`payload_json`。
- `action_plans`：`plan_id` 主键，`scope_key`，`revision`，`status`，`payload_json`。
- `action_steps`：主键 `(plan_id, step_id)`，`status`，可空 `lease_token`、`lease_expires_at`，`payload_json`。
- `action_patches`：`patch_id` 主键，`plan_id`，`base_revision`，`created_at`，`payload_json`。
- `action_artifacts`：`artifact_id` 主键，`scope_key`，`plan_id`，`step_id`，`segment_id`，`status`，`content_hash`，`input_hash`，`created_at`，`payload_json`。
- `action_gate_decisions`：`decision_id` 主键，`artifact_id`，`gate_fingerprint`，`verdict`，`created_at`，`payload_json`。
- `action_turns`：主键 `(scope_key, turn_id)`，`context_json`。

### 什么时候落库、为什么落库

**会话与执行。** `SqliteSessionStore._upsert_session` 在 `get_or_create`、`commit_turn`、`close_and_reset` 里写 `sessions` 的同名列。同一 `session_id` 再次写入只更新 `channel`、`author_id`、`status`、`updated_at`、`last_active_at`、`last_input_tokens`；已有身份列用 `coalesce` 保留。`session_key` 与已存行不一致则拒绝。这样进程重启后仍能按入口键找回当前会话，并把归属范围固定住。

`execution_store.insert_turn` 在 `commit_turn` 里插入 `turns`。`status` 就是 `completed`、`interrupted` 或 `failed`。同一 `turn_id` 已存在且不可变列一致则跳过，内容不同则 `AuditConflictError`。`memory_pending` 首次插入时在 `status='completed'` 时为 1，调度器之后清成 0，不参与这次比较。轮次要留下来，是因为提炼、反馈和调试都按 `turn_id` 回读当时的事实。感知明细由同一事务的 `insert_perception` 写入。`insert_turn` 不写 `environment_json`。环境快照由 `EnvironmentSnapshotter.capture` 调用 `SqliteExecutionStore.put_environment`，并且必须已经有这一轮、`session_id` 一致；已有且内容不同同样拒绝。`AgentRuntime.on_turn_committed` 在提交成功且 `use_memory` 时调用它，用来留下 cwd、git 和当时的模型、提示词、工具 schema、技能哈希（`environment_snapshot.py`）。

`insert_session_facts` 在 `commit_turn` 以及 `close_and_reset`（不带轮次）里写 `messages`、`message_attachments` 和 `tool_calls`。`insert_immutable` 保证同一 `message_id` / `tool_call_id` 不能换成另一份载荷。`source_type` 是消息自己的列：缺省按角色填 `user_authored`、`assistant_authored`、`tool_observed`；Gateway 对计划步骤写 `system_injected`，对失败轮次里用户消息之后的内容写 `failed_turn_partial`，对网关错误消息写 `gateway_generated`。消息和工具调用各自带 `turn_id`。拆出表是为了按 `seq_id` 重放会话，并让反馈判定用 `message:` / `tool:` 引用核对原文。

`archive` 会把指定会话标成非当前且 `completed`。仓库里的 Gateway 重开会话走的是 `close_and_reset`，没有调用 `archive`。

**任务。** `job_store.enqueue_job` 按 `dedupe_key` 插入 `jobs`。键已存在且类型、处理器版本、输入哈希、会话、轮次都相同则返回原行，否则 `IntegrityError`。领取 `claim` 把行改成 `running` 并写入 `lease_token`，过期租约可以被抢走。`complete_job` 要求租约仍有效。`fail` 在达到 `max_attempts` 时写成 `terminal_failed`，否则 `retryable_failed`。`retry` / `cancel` 要求调用方带上当前 `revision`。作业留在库里，是为了提炼和反馈在进程重启后还能按租约继续，并且同一次提交不会把「轮次已落库、作业却丢了」拆开。

`memory.extract` 的正常入队在 `SqliteMemoryReviewScheduler.flush_scope`：`record_turn` 只给 `status='completed'` 的轮次插入 `memory_review_turns`（`batch_job_id` 先空着），达到 `MemoryScheduleConfig.batch_turns` 就收成一批。`close_and_reset`、`flush_all`（进程停止）、`flush_due`（reviewer 轮询空闲 scope）也会收批。`commit_turn` 在没有调度器时退化为每个轮次直接 `enqueue_job`；`RuntimeStorage` 始终传入调度器。`memory.feedback` 在 `commit_turn` 末尾入队，每个已有未评判 `usage` 决策的 `model_key` 一条，`dedupe_key` 为 `memory.feedback:{model_key}:{turn_id}`。失败轮次也入队，注释写明要保留局部执行证据。`memory_feedback.py` 还可以 `jobs.enqueue` 续跑。`memory.extract` 的 `claim` 会跳过同 scope 里更早批次尚未结束的作业。

**技能与文档。** 技能启动读取文件，不读 `skill_versions`。文档登记使用 `memory_documents`；`MemoryRetriever` 按类型及 scope 检查权限，读取登记路径的文件，使用 `persist=False` 保持检索只读。`MarkdownDocuments` 按文档 ID 查询最新或指定修订，支持个人手册回退和恢复。

`SqliteDocumentRegistry.register` 登记 `memory_documents` 的位置、范围、用户、类型、内容哈希及最近加载时间，不保存正文。`MarkdownDocuments.read(persist=True)` 使用同一登记函数，并将有效内容变更写入版本表。

`MarkdownDocuments._insert_version` 按 `document_id + revision` 保存版本正文、哈希、修改者、原因、来源引用和创建时间。Policy、Project、User 文档首次加载或内容改变时追加；重复加载不追加。个人手册的 replace/restore 在同一事务内登记并保存新版本，再原子替换文件；失败时回滚。

**记忆。** 卡片行的统一写入是 `memory_store.put_user_memory`。它校验 `expected_revision`，然后覆盖 `memory_cards`，删掉并重写该卡的 `memory_experiences`、`memory_terms`、`memory_evidence`，再插入一行 `memory_card_versions`。调用它的位置：

- `SqliteMemoryStore.put` 与 `soft_delete`（软删除把 `status` 写成 `deleted` 并加修订）。
- `SqliteMemoryCardMutationService.apply`，由 `commit_turn` 在 `status='completed'` 时，对 `tool_name=memory_edit` 且带 `pending_mutation` 的工具调用执行。卡片修改要和本轮事实同一事务提交。
- `SqliteMemoryReviewCommitter.commit` 在提取任务持有有效租约时提交卡片；同一事务将提取决定、任务结果与实际执行完成状态写入。
- memory 模块的 `memory_embedding_worker.py` 也直接调用 `put_user_memory`（向量缓存阶段）。裁决规则不在本文展开。

`memory_conflicts` 只在 `SqliteMemoryReviewCommitter.commit` 插入，`reason` 为 `stale_or_weaker_evidence` 或 `unresolved_inference`。留下候选 JSON，是因为该次提炼没有改掉已有活动卡。

`memory_card_decisions` 的 `usage` 行由 `record_exposure` 插入，入口是 `commit_turn` 读取用户消息内存字段 `memory_exposures`（AgentLoop 在本轮注入上下文时放进消息，不落库）。同一事务写入，避免崩溃后只剩计数或只剩事实。符合代际和主模型时，`record_exposure` 把 `memory_cards.used_count` 加一，不改 `revision`。`judge_usage` 由 `memory_feedback.py` 在领取 `memory.feedback` 之后调用，回写 `result_json`、`judged_at`、`counted_at`，并经 `_write_counts` 更新 `judge_count`、`effective_count`、`helpful_count`、`harmful_count`、`recall_enabled`。`merge` 行由 `memory_consolidation.py` 调用 `record_decision` / `complete_decision`。`MemoryBuilder` 启动时 `rebuild_stats` 按决策重算计数并填写 `counted_at`。

前台执行经 `TurnRecord.memory_run` 传递，该字段标了 `exclude=True`，不写入 `turns`，与轮次和实际编辑结果原子提交。后台领取创建尝试 Run，完成、失败及租约过期更新各自尝试；共享物理调用只保存一次。租约过期不伪造耗时，迟到响应单独保存调用证据，不覆盖后继尝试。任务当前结果由 `memory_jobs` 管理，历史执行结果及当时证据由 Run 保存。

`audit_events` 的唯一写入是 `SqliteAuditStore.append`。当前 `agent/` 业务路径没有调用 `append`。表仍然随 `001` 创建，调试目录能看到它。

**评测。** `SqliteEvalStore.publish` 在哈希新时插入 `eval_datasets`、`eval_cases`、`eval_questions`；哈希相同则不再写；哈希不同抛 `DatasetVersionConflictError`。`start_run` 插入 `eval_runs`。`put_result` 核对题目属于该次运行的已发布题库，写入或更新 `eval_results`；已有 `actual_answer` 不能改成另一份回答，复议会把旧结果放进 `review_history`。`finish_run` 填写 `finished_at` 并把摘要并进 `run_json`。`build_runtime` 会构造这个 Store，`agent/` 与 `scripts/` 没有调用这些写方法；仓库里的写入出现在 `tests/storage/sqlite/`。`runtime_storage.py` 把 `memory_evals` 标成旧 CLI 名字，当前仓库没有对应命令入口。

### 什么时候被读出来用

**会话与执行。** `find` 按 `session_key AND is_current=1` 取当前会话，`Gateway._session_for` 和调试 `GET /api/debug/memory/session` 使用它。`get_session` 按 `session_id` 装回会话，调试接口在带 `session_id` 时使用，`memory_feedback.py` 也用它取会话。`_load_session` 读 `sessions` 列，再按 `session_id` 读 `session_anchors` 和 `admission_verdicts` 填回内存里的 Anchor 与定案，然后按 `seq_id` 读 `messages` 与 `message_attachments`、按时间读 `tool_calls`，装回 `Session`。`list_sessions` 只列当前会话并 `COUNT` 消息，供 `GET /api/sessions` 和 `Gateway.status`（`/api/status`）。`list_debug_sessions` 含已结束会话，供 `GET /api/debug/memory/sessions`；`status`、`author_id`、`created_at`、`updated_at` 都是列。

`SqliteExecutionStore.get_record` 按 `turns` 列装 `TurnRecord`。`memory_review_worker` 按作业里的 turn id 列表读取，再交给提炼。`memory_feedback.py` 同样用它取轮次。`list_turns` 供 `GET /api/debug/memory/turns`，并用 `perception_traces.build_count>0` 表示 `has_perception_trace`。`get_turn` 供 `GET /api/debug/memory/turn`，带上该轮消息、工具调用、`perception_trace` 和 `environment_json`。`GET /api/debug/memory/trace` 按需读取 `perception_traces.builds_json`。`gateway/trace_modules.py` 的 `_read_perception` 直接分页读同一表的汇总列，不加载构建或请求正文。`get_environment` 按 `snapshot_id` 查 `environment_json`，`EnvironmentSnapshotter.get` 包装它；生产调试读环境走 `get_turn`。

`MemoryRetriever` 在 `memory_search` / `memory_read`（`memory_tools.py`）里读 `messages` 与 `tool_calls`：`_search_messages`、`_search_tools`、`read` 的原文分页，以及 `_known_references` 生成 `message:` / `tool:` 引用。`SqliteMemoryCardDecisions._validate_evidence` 核对判定引用确实属于该 `turn_id`。`SqliteSessionArchiveReader.search_message_candidates` 按 scope 对 `content_text` 做 `py_casefold` 匹配；它挂在 `RuntimeStorage.archive` 上，当前业务路径没有调用。

**任务。** `SqliteJobStore.get` / `list` / `claim` 读 `jobs`。`memory_review_worker.process_pending` 领取 `memory.extract`，`memory_feedback.py` 领取 `memory.feedback`。`read_job` 也被 `require_lease`、`complete_job` 和 `review_committer.commit` 使用。`memory_review_turns` 被 `record_turn`、`flush_scope`、`bootstrap` 和 `claim` 的顺序守卫读取，用来知道哪些轮次还没进批次、更早批次是否已结束。

**技能与文档。** 技能启动读取文件，不读 `skill_versions`。文档登记使用 `memory_documents`；`MemoryRetriever` 按类型及 scope 检查权限，读取登记路径的文件，使用 `persist=False` 保持检索只读。`MarkdownDocuments` 按文档 ID 查询最新或指定修订，支持个人手册回退和恢复。

**记忆。** `read_user_memory` 组装卡、经验、词和证据。`SqliteMemoryStore.get` 被 `memory_edit` 在修改前读取。`search` 按 scope、状态、有效期和词表过滤，供存储层查询。`history` 读 `memory_card_versions.snapshot_json`。`MemoryRetriever._cards` 经 `query_user_memories` 读活动卡；`recall` 额外统计 `memory_card_decisions` 里已计数且 `adopted=no` 的次数；`explain_recall` 只读，不写曝光。`MemoryContextLoader.freeze` 调用 `recall` 把经验放进本轮快照。`pending_usage` 连接 `turns` 与 `sessions`，只返回已经落库且轮次处于 `completed`、`failed` 或 `interrupted` 的未评判曝光，供 `memory_feedback.py`。`get` / `get_by_key` 保留用于读取历史判定。`memory_conflicts` 在 `agent/` 里没有 `SELECT`；调试 `GET /api/debug/tables/rows` 可以分页读出。

**追踪与目录。** `GET /api/debug/traces?module=memory` 按轮次读取摘要，支持会话、轮次、任务和状态筛选。`/api/debug/traces/memory` 读取详情目录，`/run` 按需加载执行树，`/runs` 检索包括无来源轮次的维护执行，`/source` 读取已关联且同身份的当前来源。前端在 Trace 入口切换 Perception / Memory。目录接口只读现有表，不执行迁移。

**评测。** `get_dataset` 把三张题库表拼回 `MemoryEvalDataset`。`list_datasets` 列版本头。`get_run` 读 `eval_runs` 和 `eval_results`。这些读方法和写方法一样，出现在存储测试里，没有接到 `build_runtime` 的请求路径上。

## 3. 这个模块为什么出现

### 出现的理由

会话、轮次、消息、工具调用、卡片编辑、曝光计数和提炼作业要在同一次 `BEGIN IMMEDIATE` 里成功或一起回滚。`commit_turn` 把这些写放进 `Database.write`。拆成各调用方自己提交，会在崩溃后留下已改卡片但没有轮次、或已有轮次但没有 `memory.extract` 作业。

可查询的列（`session_key`、`scope_key`、`turn_id`、`dedupe_key`、`slot_key`、`status`）和整份领域 JSON 分开放。恢复会话、按轮取事实、按去重键认作业、保证一个槽位只有一张活动卡，都靠列和约束。`json_valid` 与外键在写连接上打开。

`schema_migrations` 把已经执行的 SQL 和校验和留下来。已发布的迁移文件被改过就不能再启动，避免同一文件名对应两套结构。没有 `001_runtime` 记录的旧文件要求停服后重建为 `agent.db`，迁移器不猜测旧数据该怎么转换。

WAL 和「每次读写各自开连接」让 Gateway 提交、reviewer 领取作业、调试接口只读扫描可以同时进行。写用进程内锁串行，读用 `mode=ro`，避免把一条连接交给多个线程。

`use_memory` 关掉时仍然要保存对话。记忆表和调度器随库一起创建，开关只停掉快照、工具和后台线程。`use_action` 关掉时不加载 `007`–`009`，会话事实照常写入。

### 和同类别实现为什么选它

需要跨会话恢复、并且要和作业、卡片同一事务提交的状态，放在这一个 `agent.db` 里，用编号 SQL 迁移固定结构。action 需要自己的表时，把 SQL 目录交给同一次 `migrate`，文件名顺序决定它落在 `006` 和 `010` 之间，应用仍然只有一个库文件。

另有一些状态留在各自模块的文件里，本模块不读、不写、不迁移：

- 微信长轮询游标和 `context_token` 在 `agent/core/channel/channel_wechat.py`，路径 `ROOT/data/channel/wechat_state.json`。注释写明 token 只留在 channel 内，不放进 `InboundEvent`。
- 定时任务在 `agent/core/cron/jobs.py`。`build_runtime` 把根目录设为 `data_root/users`，文件是 `{data_root}/users/{scope.storage_key}/jobs.json`。这是 cron 的 `CronJob` 列表。表 `jobs` 存的是 `memory.extract` 与 `memory.feedback`。邮件账号和增量游标写在同一用户目录的 `mail.json`、`mail_state.json`（`mail/account.py`、`mail/netease.py`，见 [mail.md](mail.md)）。
- `agent/core/memory/memory_scope.py` 的 `ensure_scope_dir` 只创建 scope 目录，不写 `scope.json`。调用方包括手册替换（根目录 `data_root/memory`）和 cron 登记（根目录 `data_root/users`）。身份不从该目录加载。
- 技能正文在 `data_root/skills`。`skill_versions` 只在哈希变化时追加备份。
- 个人手册的当前文本是 `{data_root}/memory/{scope.storage_key}/MEMORY.md`。`memory_document_versions` 保存修订，`memory_documents` 保存路径和指纹。

这些文件的写入者在渠道、cron、记忆目录和技能仓库里，崩溃时不跟 `commit_turn` 的事务绑在一起。对话事实、后台作业和卡片版本则需要那次绑定，所以进 SQLite。


每轮的感知汇总列、逐次构建与调用明细（`builds_json`）、完整请求（`request_contexts_json`）都在 `perception_traces` 同一行；调用用量保留 `input_token_count`、`output_token_count`、`cached_input_tokens`，不存原始 usage。主模型最近一次输入 token 在 `sessions.last_input_tokens`；压缩只读这个数。调试质量对话框按 iteration 切换，展示 token 和缓存命中率。模块观察页 `/observe/:module` 按后端目录的 module_id、order 和字段 group 分类。
