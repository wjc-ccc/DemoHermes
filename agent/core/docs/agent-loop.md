# AgentLoop

`agent/core/agent_loop.py` 的 `AgentLoop.run_turn` 执行一个会话里的一次用户回合。输入是内存中的 `Session` 和 `Message`，输出是 `agent/types/conversation.py` 的 `TurnResult`。循环不识别渠道、队列和平台字段。观测经 `AgentLoopTrace.emit` 进入 `agent/core/event_bus.py` 的 `EventBus`。`AgentLoop` 与 `AgentLoopTrace` 不调用 store。

## 1. 这个模块怎么做

一次 `run_turn` 完成四件事：给这次用户消息分配 `turn_id` 并写入会话；按迭代调用 Perception 组请求、调用主模型、在需要时执行工具并把结果回注；把锚点、准入定案和记忆曝光留在内存会话上；用 `TurnResult` 告诉调用方这次回合是否完成。磁盘上的会话事实由调用方在返回之后提交。

### 数据怎么流动

生产入口是 `agent/core/gateway/gateway.py` 的 `Gateway._run_turn`。`_inbound_dispatch_loop` 按 `session_key` 把入站事件交给 `_process_inbound`，再进 `_handle`。`/help`、`/new`、`/reset` 在 `_handle` 短路，其余调用 `_run_turn`。`Gateway.run_plan` 的内部函数 `run_step` 也调用 `_run_turn`，额外传入 `assembly_policy` 和 `message_metadata`（`origin` 为 `action_plan`）。

`_run_turn` 用 `_session_for` 取得 `Session` 和 `IdentityScope`，用 `build_user_message` 把 `InboundEvent` 变成 `role=user` 的 `Message`。Memory 启用时先 `memory_context.freeze`，得到 `MemorySnapshot`。随后调用：

`loop.run_turn(session, user_msg, memory_snapshot=snapshot, memory_scope=scope, ephemeral_prompt=event.channel_prompt, assembly_policy=assembly_policy)`

返回的 `TurnResult` 含 `final_text`、`session_id`、`turn_id`、`completed`、`interrupted`、`error`。`AgentLoop` 构造返回值时不把 `interrupted` 设为 `True`，该字段保持默认 `False`。`_run_turn` 在 `completed` 时用 `final_text` 做出站文本，未完成时用 `error` 或失败文案，并在回复 metadata 里带上 `turn_id`、`session_id`、`session_key`。

`scripts/golden_eval.py`、`scripts/golden_memory_runtime.py`、`scripts/daily_memory_runtime.py`、`scripts/run_golden_cached_jev.py` 各自构造 `AgentLoop` 后直接调用 `run_turn`，传入自己的 `Session` 与用户 `Message`，接收 `TurnResult`。这些脚本不经过 `Gateway._run_turn`。

`run_turn` 内部顺序如下。

1. `uuid.uuid4().hex[:12]` 成为 `turn_id`，写入 `user_message.trajectory_id`。`session.add_message` 把用户消息追加进内存会话，并重写该消息的 `session_id`、`seq_id`，同时更新会话的 `updated_at`、`last_active_at`。
2. `AgentLoopTrace.emit("turn_start", ...)` 发布 `LoopEvent`。`data` 含 `user_text`（`_PREVIEW` 为 100 字符）和 `message_count`。
3. `tool_handler.begin_turn` 接收 `TurnContext`：`session_id`、`session_key`、`turn_id`、`source_message_id`、`author_id`、`channel`、`memory_scope`、`assembly_policy`、`agent_id`（取自 `LoopConfig.agent_id`）。返回 `ToolTurnContext`。这个对象只活在本次调用的局部变量里。
4. `_freeze_skills` 在 `skills` 非空时调用 `SkillRegistry.freeze(user_id=memory_scope.user_id)`，得到 `SkillSnapshot`（`selected`、`user_id`）。摘要和 `use_skill` 正文都由这份快照的 `render()` / `render_loaded()` 生成。`skills is None` 时结果是 `None`。`tool_context.with_skills` 挂上这份快照。随后 `tool_handler.freeze(tool_context)` 得到 `ToolSnapshot`。同一次 `run_turn` 的后续迭代不再调用这两个 `freeze`。
5. 迭代上限取 `tool_context.max_iterations`，该值为空时用 `LoopConfig.max_iterations`。每一轮：
   - `perception.build` 传入 `session`、`snapshots=(memory_snapshot, skill_snapshot, tool_snapshot)`、`ephemeral_prompt`、`trace_id=turn_id`、`iteration`。空快照会在内部跳过。返回 `PerceptionResult`。循环读 `messages`、`tool_schemas`、`anchor`、`anchor_updated`、`verdicts`、`verdicts_updated`、`metrics`、`output_token_limit`。`anchor_updated` 且 `anchor` 非空时，用它替换 `session.context_anchor`。`verdicts_updated` 时，用 `verdicts` 覆盖 `session.context_verdicts`。
   - `tool_schemas` 原样发给 API；完整请求由 `RequestContextRecorder` 在实际调用时独立保存，质量摘要和事件不重复携带正文。`emit("llm_request")` 的 `data` 含 `iteration`，以及 `PerceptionMetrics.event_data()`。该方法排除 `trace_id`，逐条 `records` 不进入事件。
   - `_chat_with_retry` 先调用 `prepare_model_messages`（按 `model.supports_images` 处理请求副本，不改 `Session`），再 `model.chat(messages, tools=schemas or None)`。`output_token_limit` 非空时附带 `max_tokens`。空列表在 `tools or None` 处变成 `None`。`BaseModel.chat` 的约定是 `None` 表示本轮不提供工具。返回 `ModelResponse`：`text`、`tool_calls`（`ToolCallRequest` 的 `id`、`name`、`arguments`、`arguments_raw`）、`finish_reason`、`usage`。`raw` 被排除在序列化之外。
   - 这次 `chat` 成功返回后，`_record_memory_exposure` 与 `_record_manual_memory_exposure` 把曝光字典追加到当前用户消息的 `metadata["memory_exposures"]`。
   - `emit("llm_response")` 带 `iteration`、`text_preview`、`tool_calls`（仅 `name` 与 `arguments`）、`finish_reason`、`usage`。
6. `finish_reason == "length"` 时，`build_assistant_message` 写入一条助手消息，`status="failed"`，`metadata` 含 `iteration` 和 `finish_reason`。`emit("turn_error")` 的 `error` 为 `model_output_truncated`。返回 `completed=False`，`final_text` 为已生成文本或 `None`。这批未完成的工具调用不进入 `handle_batch`。
7. 模型返回工具调用时，补齐缺失的请求 ID，先把助手消息与原始 API usage 写入 Session，再通过 `tool_context` 调用 Handler 执行本批工具。结果作为 tool 消息回注；成功读回实际投影过的历史结果时，更新准入定案并钉住原文。
8. 没有工具调用时，纯文本助手消息入会话。`emit("turn_end")` 带 `final_text` 预览和 `iterations`。返回 `completed=True`，`final_text` 为模型文本。
9. 迭代耗尽仍未终答时，写入固定兜底助手文本「（抱歉，这个问题需要的推理步骤超出了我的上限，请换个问法或拆小一点再试。）」。`emit("turn_error")` 的 `error` 为 `max_iterations`。返回 `completed=False`，`final_text` 为该兜底句，`error="max_iterations"`。

构建或模型失败时的出口：

- `AnchorCompactionError`：`PerceptionTrace.record_failure(turn_id, iteration, "anchor_compaction_failed")`，`turn_error` 另带 `anchor_error_code=exc.code`，返回 `completed=False`，`error="anchor_compaction_failed"`，`final_text=None`。
- 其他构建异常：`record_failure(..., "context_build_failed")` 后原样抛出。`Gateway._run_turn` 的 `except` 在用户消息尚未入会话时补上它，并自造 `completed=False` 的 `TurnResult`，`turn_id` 取 `user_msg.trajectory_id`，否则新生成 12 位十六进制。
- `_chat_with_retry` 次数用尽后抛出最后一次异常。`run_turn` 捕获后发 `turn_error`，`error` 文本为 `模型调用失败: {异常}`，返回未完成，`final_text=None`。

`agent/core/agent_loop_trace.py` 的 `AgentLoopTrace.emit` 只组装 `LoopEvent` 并调用 `EventBus.publish`。`tool_start` 与 `tool_result` 由 `ToolHandler._handle_one` 和 `ToolDispatch.dispatch` 调用。`tool_call_start` 的 data 是 `tool_call_id`、`name`、`arguments`。`tool_call_result` 的 data 是 `tool_call_id`、`name`、`ok`、`result_preview`（100 字）、`error`、`duration_ms`；`action_evidence` 存在时加上 `ledger_entry_id`、`action_status`。`Gateway._outbound_dispatch_loop` 另发 `outbound_reply`（`channel`、`text_preview` 前 300 字、`error`），该事件不从 `AgentLoop` 发出。

`EventBus.subscribe` 返回 `queue.Queue`，默认 `maxsize=500`，并把队列放进订阅列表。`publish` 在锁外对每个队列 `put_nowait`。队列满时丢掉该订阅者的这一条事件，不阻塞 `run_turn`。生产代码里的订阅方是 `agent/core/gateway/http_api.py` 的 `_Handler._handle_sse`：取出 `LoopEvent`，写成 SSE 的 `data:` 行；心跳超时写 `: ping`。断开时 `unsubscribe`。

### 内部逻辑和组成部分

这一层在进程里是四个长期对象，加上循环调用的消息函数。

`AgentLoop` 的构造参数是 `model`、`perception`、`tool_handler`、`skills`、`trace`、`config`、`memory_usage`。`config` 缺省为 `LoopConfig()`。类上不保存当前回合的 `TurnContext`。`_memory_usage` 只作为曝光开关：`build_runtime` 在 Memory 已装配、且 `memory_experience_config` 为 `None` 或 `enabled` 时传入 `storage.card_decisions`，否则传入 `None`。循环不调用该对象的方法。

`LoopConfig` 只包含 `max_iterations=1000`、`model_retries=2` 和 `agent_id="main"`。迭代次数为正整数，重试次数为非负整数，agent_id 不得为空。工具结果不再分配 token 预算。

`AgentLoopTrace` 持有 `events`（`EventBus`）和 `perception`（`agent/core/perception/perception_trace.py` 的 `PerceptionTrace`）。`emit` 填写 `LoopEvent` 的 `type`、`turn_id`、`session_id`、`session_key`、`data`。`event_id` 与 `created_at` 由 `agent/types/events.py` 的字段默认值生成。`EventType` 列出 `turn_start`、`llm_request`、`llm_response`、`tool_call_start`、`tool_call_result`、`turn_end`、`turn_error`、`outbound_reply`。`LoopEvent.type` 的注解是 `str`。循环另外发布 `context_admission_miss`，载荷为 `message_id`、`tool_call_id`、`source`、`score`、`reason`，这些值来自 `mark_readback_miss` 返回的 pinned 定案。

`agent/core/building_messages.py` 提供三个组装函数。`build_user_message` 由 `Gateway._run_turn` 在进入循环前调用：正文是事件文本加上图片、文件的未解析说明，`metadata["channel"]` 来自 `event.source.channel`，有回复目标时写入 `metadata["source_message_id"]`。模块注释写明 `channel_prompt` 不进入这条消息；循环把它作为 `ephemeral_prompt` 交给 `perception.build`。`build_assistant_message` 把模型文本变成 `role=assistant` 的 `Message`；带工具请求时，重复或空的 `id` 会换成新的十六进制，并写入 `metadata["tool_calls"]`。`build_tool_message` 在 `record.ok` 时用 `result_json.text`，否则正文为 `工具执行失败: {record.error_text}`。`metadata["tool_call_id"]` 优先用 `provider_tool_call_id`，否则用 `tool_call_id`，并写入 `tool_name`。`tool_call_ids` 列表放的是事实 id。

重试只包住主模型调用。`_chat_with_retry` 的尝试次数是 `model_retries + 1`。每次尝试在 `finally` 里调用 `PerceptionTrace.record_model_call`，追加一个 `ModelCallSnapshot`：`attempt`、`provider`（`model.name`）、`model`（`model.model_name`）、`started_at`、`finished_at`、`duration_ms`、原始 `usage`、`normalized_usage` 得到的 `input_token_count` 与 `output_token_count`、`error`，以及 `response_metadata` 的 `finish_reason`、`response_id`、`served_model`、`system_fingerprint`。响应文本去空白后为空、没有工具调用、且 `finish_reason != "length"` 时，抛出 `RuntimeError("empty_model_response")`，计入同一次重试。失败且仍有剩余次数时，休眠 `0.5 * (attempt + 1)` 秒。构建上下文的失败不进入这个循环。

上下文裁剪的实现在 Perception。循环每一轮把当前 `Session` 交给 `PerceptionBuilder.build`，用返回的 `messages` 作为本次 `chat` 的输入。`PerceptionBuilder.build` 在返回前调用 `PerceptionTrace.record`。裁剪若产生新锚点或新定案，循环写回 `session.context_anchor` 与 `session.context_verdicts`。工具结果进入会话后，下一轮再次 `build`。`_pin_readback` 用 `PerceptionTrace.get(turn_id)` 收集各次 build 的 `applied_admission_message_ids`，调用 `mark_readback_miss`。有 pinned 定案时替换 `session.context_verdicts` 并发出 `context_admission_miss`。`context_verdicts` 为空或引用不是字符串时，这个函数直接返回。

记忆曝光写在当前用户消息上，键为 `memory_exposures`。每条含 `card_id`、`card_revision`、`model_key`、`card_content`、`context`。`model_key` 来自 `experience_model_key(self.model)`。同一 `(card_id, card_revision, model_key)` 只保留一条。经验卡路径要求 `_memory_usage`、快照、scope 都存在，快照的 `scope.storage_key` 与本轮 scope 相同，`snapshot.session_id` 等于本会话，且快照有 `experience_cards`；本次 `PerceptionResult.records` 里还要有 `kind=="memory_experience"` 且 `decision=="selected"` 的记录。计数看的是这条记录，不看 user 正文是否包含某段渲染文本。`context` 含 `first_iteration`、`exposed_at`、`source_user_message_id`、`after_seq`。手动路径只认本 `turn_id` 上 `ok` 的 `memory_read`：`readback_reference` 以 `card:` 开头，`result_json["card_revision"]` 为大于等于 1 的整数，`result_json["reference"]` 等于该引用，且 `(provider_tool_call_id 或 tool_call_id, result_json.text)` 出现在这次请求的 tool 消息里。其 `context` 另含 `exposure_source="memory_read"` 和 `tool_call_id`。搜索摘要不进入这条路径。

循环对相邻模块的调用边界：

- Perception：`PerceptionBuilder.build`。传入会话、一组快照（记忆、技能、工具）、临时提示、trace id、迭代号。拿回 `PerceptionResult`，其中 `tool_schemas` 就是本次请求的工具 schema。循环单独处理的异常是 `AnchorCompactionError`。
- Memory：循环不调用检索、提炼或卡片写入。`MemorySnapshot` 与 `IdentityScope` 由 `Gateway._run_turn` 在进入 `run_turn` 之前传入。循环只把曝光字典放进用户消息 metadata。
- Tool：`begin_turn`、`freeze`、`handle_batch`。传入 `TurnContext`，或工具请求加 `ToolTurnContext`。拿回 `ToolTurnContext`、本 turn 一份 `ToolSnapshot`、`ToolCall` 序列。
- Action：循环源码不导入 Action。启用时，`handle_batch` 内部的 `ToolHandler._prepare` 会调用账本。那次写入发生在 `run_turn` 返回之前，函数与表属于 Action。
- Model：`model.chat`。传入消息列表、工具 schema、可选 `max_tokens`。拿回 `ModelResponse`。
- Prompt：循环不调用 prompt 模块。`ephemeral_prompt` 原样进入 `perception.build`。

`ToolTurnContext.max_iterations` 在 `agent/types/tools.py` 的 `ToolTurnContext.from_action` 里取自 Action 上下文。普通 `begin_turn`（未启用 Action）构造的 `ToolTurnContext` 不填这个字段，于是上限回到 `LoopConfig.max_iterations`。

### 什么时候被加载

`agent/core/runtime.py` 的 `build_runtime` 构造唯一的 `AgentLoop`，赋给局部变量 `loop`，再传给 `Gateway(loop=loop, ...)` 和 `AgentRuntime(..., loop=loop, ...)`。构造顺序是：`EventBus` 与 `PerceptionTrace`，然后 `AgentLoopTrace(events, perception_trace)`；技能目录、工具注册、可选的 `MemoryBuilder` 与 `build_action_runtime`、`PerceptionBuilder` 完成之后，才执行 `AgentLoop(...)`。`config` 使用 `RuntimeConfig.loop_config`，缺省则 `LoopConfig()`。`model` 来自 `ModelRegistry.get()`。`tool_handler` 在启用 Action 时是 `action.handler`，否则是 `ToolHandler(ToolDispatch(trace, registry=tools), registry=tools)`。

`AgentRuntime.start` 不重建循环。它在 Action 启用时先 `action.recover`，然后 `gateway.start`，并按开关启动调度器与 Memory reviewer。一次用户消息不会新构造一个 `AgentLoop`。

### 什么时候更新

`LoopConfig` 构造后字段不可改。更换 `max_iterations`、`model_retries`、`agent_id` ，需要再次调用 `build_runtime`。

每次 `run_turn` 更新调用方传入的 `Session`，以及共享的 `PerceptionTrace` 和 `EventBus`：

- `session.add_message` 追加用户消息、各轮助手消息、工具消息，以及超限时的兜底消息。
- `session.tool_calls` 追加本轮 `ToolCall`。
- `context_anchor` 在 `anchor_updated` 时替换。`context_verdicts` 在 `verdicts_updated` 或读回钉住时替换。
- `PerceptionBuilder.build` 记录质量摘要。Loop 追加真实调用摘要、失败、成功请求的唯一实际投影数及即时读回误判；trace 不保存消息、schema 或投影 ID。主模型返回后更新 `Session.latest_model_usage`，新消息不再写 metadata.usage；终局 API 失败清空该状态。
- `commit_turn` 成功后，`Gateway._run_turn` 调用 `PerceptionTrace.finish(turn_id)`，把该 turn 从 `_pending` 移入已完成窗口。窗口长度默认 100，超出时丢掉更早的已完成 turn。提交抛错时不调用 `finish`，该 turn 留在 `_pending`。
- `SkillSnapshot` 和 `ToolSnapshot` 在 turn 开始时各冻结一次，迭代过程中不重新 `freeze`。
- SSE 连接建立或断开时，`EventBus._subscribers` 增减。已发布事件留在各队列里，循环不保留一份待补发的副本。

## 2. 什么内容落到数据库

`agent_loop.py` 与 `agent_loop_trace.py` 没有 session、execution、trace、audit、action 的写入调用。它们改内存 `Session`，往 `PerceptionTrace` 记快照，往 `EventBus` 发 `LoopEvent`。

回合事实在 `run_turn` 返回或抛出之后，由 `Gateway._run_turn` 调用 `agent/core/storage/sqlite/session_store.py` 的 `SqliteSessionStore.commit_turn` 写入。该函数在一个写事务里调用 `_upsert_session`、`execution_store.insert_turn`、`insert_session_facts`，再处理卡片、曝光和审查作业。索引时间经 `milliseconds` 存成 UTC Unix 毫秒。JSON 载荷保留领域对象里的原始时间浮点。

`traces` 与 `trace_items` 的写入函数是 `agent/core/storage/sqlite/trace_store.py` 的 `put_trace`，调用方是 Memory review committer，模块列为 `memory`。`audit_events` 的写入函数是 `SqliteAuditStore.append`。`agent` 包内没有对它的调用。本循环的 `LoopEvent` 不进入这两张表。

启用 Action 时，`run_turn` 返回前还有一次间接写库：`ToolHandler._prepare` 调用 `ledger.begin_attempt`，向 `action_attempts` 插入一行。`commit_turn` 若已 `attach_action_commit_hook`，还会调用 `before_commit`、`record_mutation`、`finish_turn`。这些语句的列属于 Action store。

### 落了哪些内容、字段是什么

列名以 `agent/core/storage/sqlite/schema/001_runtime.sql` 经 `010_storage_contract.sql` 改名后的 INSERT 为准。`payload_json` 已改为 `session_json`、`turn_json`、`message_json`。`tool_calls.tool_call_json` 与 `trajectory_id` 已由 `022_tool_call_columns.sql` 拆成独立列后删除。`turns.completed_at` 改为 `finished_at`，`turns.error_code` 改为 `error_text`。

`SqliteSessionStore._upsert_session` 写入 `sessions` 的列是 `session_id`、`session_key`、`scope_key`、`channel`、`last_active_at`、`session_json`。`is_current` 不在这条 INSERT 里，建表默认 1。主键冲突时只更新 `last_active_at`、`session_json`。`session_json` 是 `Session.model_dump`，排除 `messages`、`tool_calls`、`context_anchor`、`context_verdicts`，因此含 `summary`、`session_key`、状态、作者和时间。消息正文不在这列。同一事务把合法 Anchor 写入 `session_anchors`，把 `context_verdicts` 替换进 `admission_verdicts`。

`execution_store.insert_turn` 写入 `turns` 的列是 `turn_id`、`session_id`、`sequence_no`、`status`、`started_at`、`finished_at`、`error_text`、`turn_json`、`created_at`、`input_token_count`、`output_token_count`。`sequence_no` 为该会话 `COALESCE(MAX(sequence_no), -1) + 1`，第一回合是 0。`status` 在 `turn.interrupted` 时为 `interrupted`，否则 `completed` 为真时为 `completed`，否则为 `failed`。循环返回值的 `interrupted` 保持 `False`，故其回合是 `completed` 或 `failed`。`error_text` 等于 `TurnRecord.error`。`created_at` 与 `finished_at` 都取 `milliseconds(turn.finished_at)`。同一 `turn_id` 已存在且 JSON 内容不同时抛 `AuditConflictError`。`environment_json` 不由 `insert_turn` 填写。

`turn_json` 是 `agent/types/memory/source.py` 里 `TurnRecord.model_dump_json()`。字段为 `turn_id`、`session_id`、`scope`、`user_message_id`、`assistant_message_ids`、`tool_call_ids`、`started_at`、`finished_at`、`completed`、`interrupted`、`error`、`perception_trace`、`input_token_count`、`output_token_count`。`Gateway._run_turn` 在调用 `commit_turn` 前组装这个对象：`user_message_id` 是本轮用户消息；`assistant_message_ids` 是 `seq_id` 大于该用户消息且 `role=assistant` 的消息；`tool_call_ids` 是 `turn_id == result.turn_id` 的工具调用。未完成时，这两份 id 的收集发生在 `_mark_failed_turn_messages` 和 `_append_gateway_error` 之后，因此失败文案那条助手消息的 id 会进入 `assistant_message_ids`。`perception_trace` 来自 `PerceptionTrace.get(result.turn_id).model_dump(mode="json")`，没有该 turn 时为 `None`。两个 token 列来自 `PerceptionTurnTrace` 的同名属性：把各次 purpose=main 的调用 usage 归一后相加；任一调用缺计数则整列为 `None`。

`insert_session_facts` 写入 `messages` 与 `tool_calls`。行已存在且 payload 不同时抛 `AuditConflictError`。

`messages` 的列是 `message_id`、`session_id`、`turn_id`、`seq_id`、`role`、`content_text`、`source_type`、`created_at`、`message_json`。`message_json` 是整条 `Message`，含 `trajectory_id`、`content`、`status`、`tool_call_ids` 和 `metadata`（`tool_calls`、`iteration`、`memory_exposures`、`finish_reason`、`origin`）。`turn_id` 仅在消息属于本轮时填写：id 等于用户消息或某条助手消息，或 `tool_call_ids` 与本轮工具 id 相交。`source_type` 先看 origin，再看 role：

- `metadata.origin == "gateway_error"` 时为 `gateway_generated`
- `metadata.origin == "failed_turn"` 时为 `failed_turn_partial`
- 否则 `user` 为 `user_authored`，`assistant` 为 `assistant_authored`，`tool` 为 `tool_observed`，`system` 及其他 role 为 `system_injected`

未完成时，`Gateway._run_turn` 在 `commit_turn` 之前把用户消息之后已有消息的 `origin` 设为 `failed_turn`，并追加一条 `origin=gateway_error`、`status=failed` 的助手消息。origin 判断先于 role，所以失败回合里已经写入的工具消息，其 `source_type` 是 `failed_turn_partial`。成功终答不走这两步，工具消息保持 `tool_observed`。

`tool_calls` 的列是 `tool_call_id`、`session_id`、`turn_id`、`tool_name`、`status`、`created_at`、`provider_tool_call_id`、`readback_reference`、`error_text`、`effect_state`、`finished_at`、`duration_ms`、`arguments_json`、`result_json`。回注文本在 `result_json.text`。`turn_id` 仅当 `tool_call_id` 属于 `TurnRecord.tool_call_ids` 时填写。重新加载时填回 `ToolCall.turn_id`。

同一事务里，下列写入读的是循环留在会话上的数据，函数不在 `agent_loop.py`：

- 用户消息 `metadata["memory_exposures"]` 交给 `SqliteMemoryCardDecisions.record_exposure`。插入 `memory_card_decisions` 的列是 `id`、`scope_key`、`card_id`、`card_revision`、`decision_type`（固定 `'usage'`）、`turn_id`、`model_key`、`result_json`、`dedupe_key`、`created_at`。`judged_at` 与 `counted_at` 保持空。`dedupe_key` 为 `usage:` 加上 `card_id`、`card_revision`、`turn_id`、`model_key` 的 JSON。`result_json` 是 `{"context": ...}`。context 含循环暂存的 `first_iteration`、`exposed_at`、`source_user_message_id`、`after_seq`；手动读卡另含 `exposure_source`、`tool_call_id`。函数再写入 `scope` 和卡片快照，以及 `card_content`。卡片须为 `reusable_experience`，且传入修订号不超过当前修订，否则函数返回 `None`、不插入。`_generation_matches` 另要求 `stats_generation_start`（缺省 1）小于等于本次 `card_revision`，且该修订不大于卡片当前 `revision`。满足时，若 metadata 没有 `stats_model_key`，先写成这次的 `model_key`；与 `model_key` 相同时才执行 `UPDATE memory_cards SET used_count=used_count+1, metadata_json=? WHERE id=? AND revision=?`。`used_count` 来自 `013_memory_card_decisions.sql`，`metadata_json` 来自 `004_atomic_cards.sql`。
- `turn.completed` 且未 `interrupted`、工具名为 `memory_edit`、`pending_mutation` 非空时，`SqliteMemoryCardMutationService.apply` 在同一连接上改卡片。列属于 Memory。
- `agent/core/storage/sqlite/runtime_storage.py` 的 `RuntimeStorage` 总是把 `SqliteMemoryReviewScheduler` 传给 `SqliteSessionStore`。`record_turn` 仅在 `turn.completed` 且未 `interrupted`、且 `memory_review_turns` 尚无该 `turn_id` 时插入一行：`turn_id`、`scope_key`、`ordinal`（该 scope 的 `MAX(ordinal)+1`）、`batch_job_id`（空）、`created_at`。表定义在 `002_memory_cycle.sql`。待审行数达到 `MemoryScheduleConfig.batch_turns` 时，同一事务调用 `flush_scope`。它用 `enqueue_job` 插入 `jobs`，`job_type='memory.extract'`，`input` 为 `scope_key`、`turn_ids`、`trigger_type='cadence'`，再把这些 `memory_review_turns.batch_job_id` 更新为该 job 的 id。`review_scheduler is None` 时走 `commit_turn` 的 else：直接 `enqueue_job`，`job_type='memory.extract'`，`job_id` 与 `dedupe_key` 后缀都是 `turn_id`，`input` 为 `turn_id`、`from_turn_no`、`to_turn_no`、`trigger_type='turn_committed'`。`build_runtime` 打开的存储不走这个 else。
- 本轮 `decision_type='usage'` 且 `judged_at IS NULL` 的每个 `model_key`，再 `enqueue_job`：`job_type='memory.feedback'`，`handler_version` 来自 `feedback_handler_version(model_key)`，`dedupe_key` 为 `memory.feedback:{model_key}:{turn_id}`，`input` 为 `turn_id` 与 `model_key`。`enqueue_job` 写入 `jobs` 的列是 `id`、`job_type`、`handler_version`、`session_id`、`turn_id`、`dedupe_key`、`input_hash`、`input_json`、`status`（`'pending'`）、`created_at`、`available_at`。`input_hash` 是 `input_json` 的 SHA-256。

`commit_turn` 成功且 Memory 启用时，`AgentRuntime.on_turn_committed` 调用 `EnvironmentSnapshotter.capture`，再由 `SqliteExecutionStore.put_environment` 把快照写入已有行的 `turns.environment_json`。这发生在 `commit_turn` 返回之后。Memory 关闭时 `build_runtime` 把 `environment` 设为 `None`，没有这步。循环不调用 `put_environment`。

### 什么时候落库、为什么落库

写入时刻是 `run_turn` 已经返回或已经抛出、`Gateway._run_turn` 组好 `TurnRecord` 之后、出站 `OutboundReply` 返回之前。完成、模型失败、截断、超迭代、构建异常被 Gateway 接住的情况，都会调用 `commit_turn`。`commit_turn` 自己失败时，回复仍然返回，metadata 写入 `persistence_error`；有未提交的 `memory_edit` 时，回复文本改为记忆写入失败。这条路径不调用 `PerceptionTrace.finish`，也不调用 `on_turn_committed`。

`sessions`、`messages`、`tool_calls` 要在本回合结束时落库，因为下一回合的 `get_or_create` 必须把锚点、准入定案、原文和工具事实装回 `Session`，再交给下一次 `perception.build`。`turns` 保存回合身份、状态、token 合计，以及 `perception_trace` 里每次迭代的质量指标、调用 usage 与 error，调试接口按 `turn_id` 读取。曝光行和 `memory.feedback` 作业放在同一事务，`commit_turn` 的注释说明这是为了避免崩溃后留下与事实脱节的计数。`record_exposure` 一侧的 `pending_usage` 注释写明失败与中断轮次同样保留局部执行证据，因此未完成回合的消息和工具行也会插入。`memory_review_turns` 只登记 `completed` 且未中断的回合，用来按 scope 累积到批次后再做 `memory.extract`。

`LoopEvent` 停在 `EventBus` 的队列里。`EventBus` 的类注释写明订阅满时丢事件：观测可以丢，发布不能堵住主链路。因此 SSE 断开或队列满不会回滚已经生成的 `TurnResult`，也不会补写 `traces`。

### 什么时候被读出来用

下一用户回合从库里装回会话。`Gateway._session_for` 调用 `SqliteSessionStore.get_or_create`，已有当前行时走 `_load_session`：读 `sessions.session_json`，按 `session_id` 读 `session_anchors` 和 `admission_verdicts` 填回内存字段，按 `seq_id` 读 `messages.message_json`，按 `created_at, tool_call_id` 读 `tool_calls` 的独立列，还原 `Session`。这个对象再次进入 `run_turn`，再进入 `perception.build`。上一回合写入两张表的 Anchor 和定案由此回到下一次裁剪：已覆盖的旧轮次不再当原文发送，定案决定工具结果留全文、裁短还是移出。

本回合提交前，循环和 Gateway 读的是内存迹。`_pin_readback` 使用本次 run_turn 局部维护的实际投影消息集合，与 trace 保留窗口无关。`Gateway._run_turn` 用同一次 `get` 填充 `TurnRecord.perception_trace` 和两个 token 计数。

提交之后的读取：

- `SqliteExecutionStore.get_record` 从 `turns.turn_json` 还原 `TurnRecord`。
- `list_turns` 与 `get_turn` 返回回合摘要、`message_json`、工具的 `observation_payload`，以及 `turn_json` 里的 `perception_trace`。`http_api.py` 的 `_handle_debug_turns`、`_handle_debug_turn` 调用它们。`_handle_debug_trace` 优先使用已提交的 `perception_trace`；没有则用内存中的 `PerceptionTrace.get(turn_id)`，未给 `turn_id` 时用 `latest`。
- `SqliteSessionArchiveReader.search_message_candidates` 按 `messages.content_text` 在 scope 内搜索历史消息。
- `agent/core/storage/sqlite/memory_retrieval.py` 读取 `messages` 与 `tool_calls` 的结果列、错误列和参数列做检索。
- `SqliteMemoryCardDecisions.pending_usage` 连接 `memory_card_decisions`、`turns` 和 `sessions`，只消费 `status` 已是 `completed`、`failed` 或 `interrupted`、且 `judged_at IS NULL` 的 usage 行。
- `_handle_sse` 读的是 `EventBus` 队列中的活 `LoopEvent`，不查询上述表。

## 3. 这个模块为什么出现

### 出现的理由

一条用户消息进入 Gateway 之后，模型可能要求工具，工具结果必须回到下一次模型请求，主模型可能瞬时失败或返回空内容，上下文会随着工具结果变长而需要重新构建。这些步骤共享同一个 `turn_id`、同一份 `SkillSnapshot`、同一份 `ToolSnapshot`，以及同一份正在增长的 `Session`。`AgentLoop.run_turn` 把它们关在一次调用里，对 Gateway 的类型边界是 `Session + Message → TurnResult`。会话槽、入站出站和 `commit_turn` 仍留在 `Gateway._run_turn`。`agent_loop.py` 文件头写明循环不认识 Channel、队列和平台字段，也不写磁盘。

进程里只构造一个 `AgentLoop`。每次用户回合独立的是一次 `run_turn`：新的 `turn_id`，局部 `TurnContext`，turn 开始时冻结一次技能，迭代变量不放到 `AgentLoop` 的属性上。同一会话的下一句话是下一次 `run_turn`。它重新调用 `perception.build`，并看到上次 `commit_turn` 之后由 `get_or_create` 装回的消息、锚点和定案。

### 和同类别实现为什么选它

同仓库里与此并列的做法，是 `Gateway._run_turn` 在拿到 `Session` 和用户 `Message` 之后直接调用一次 `model.chat`。当前代码把这一回合交给 `AgentLoop.run_turn`。一次 `chat` 覆盖不了循环里已经写明的四段控制。

迭代。`run_turn` 用 `for iteration in range(1, iteration_limit + 1)` 包住构建、请求和完成判定。每一轮都用同一份已冻结快照重新 `perception.build`，再进入 `_chat_with_retry`。工具 schema 不在迭代里重取。只有模型给出无工具调用的文本时才 `return` 完成结果。上限默认是 `LoopConfig.max_iterations` 的 1000；`ToolTurnContext.max_iterations` 有值时改用它。耗尽后写入兜底助手消息，`metadata["iteration"]` 为该上限，`TurnResult.error` 为 `max_iterations`，`completed=False`。单次 `model.chat` 没有这个停止条件，也没有按迭代号把中间助手消息留在 `Session.messages` 里。

工具回合。`ModelResponse.has_tool_calls` 为真时，循环把助手消息写入 `Session`，`handle_batch` 执行，`build_tool_message` 把每条 `ToolCall` 追加为 `role=tool`，然后 `continue`。下一轮 `perception.build` 读到的 `session.messages` 已包含这些回注。`finish_reason == "length"` 的检查写在工具分支之前，截断批次不执行。`ToolDispatch.dispatch` 把 `ToolCall.turn_id` 设成同一个 `turn_id`，提交时才能收进 `TurnRecord.tool_call_ids`。Gateway 若在 `_run_turn` 里只调用一次 `model.chat`，工具结果没有写回 `Session` 并再次请求的步骤，同一次 `turn_id` 也无法继续推理。

重试。`_chat_with_retry` 对主模型异常和 `empty_model_response` 做 `model_retries + 1` 次尝试，默认共 3 次。失败且仍有次数时按 `0.5 * (attempt + 1)` 秒休眠。每一次尝试，包括失败的那次，都通过 `record_model_call` 进入 `PerceptionTrace`，提交后进入 `turns.turn_json` 的 `perception_trace`。次数用尽才把整个 turn 标成 `模型调用失败: ...`。这段计数、退避和逐次快照位于 `model.chat` 之外。`Gateway._handle` 和 `_run_turn` 里没有对应的循环。

每次迭代把已追加工具结果的 Session 交回 Perception，保留新的 Anchor 和准入定案；读回钉住的正文在下次构建生效。这些状态随 session_json 提交。工具批次直接使用本轮的 ToolTurnContext，不计算预计剩余 token。

因此一次用户回合对应一次 `AgentLoop.run_turn`。循环对象仍是 `build_runtime` 注入 Gateway 的那一个进程级实例。
