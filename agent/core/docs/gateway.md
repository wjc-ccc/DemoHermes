# Gateway

Gateway 是进程内的请求枢纽。渠道把已经解析好的 `InboundEvent` 交给它，它按 `session_key` 串行执行，再把 `OutboundReply` 送回对应渠道。实现集中在 `agent/core/gateway/`：`gateway.py` 的 `Gateway`、`message_bus.py` 的 `MessageBus`、`session_key.py` 的 `build_session_key` / `parse_session_key`、`http_api.py` 的 `FrontierHttpServer`、`trace_modules.py` 的只读 trace 适配器，以及 `__init__.py` 导出的 `Gateway`、`MessageBus`、`build_session_key`、`FrontierHttpServer`。`parse_session_key` 和 `trace_modules` 不在 `__all__` 里，调用方直接按模块导入。

## 1. 这个模块怎么做

### 数据怎么流动

渠道边界停在 `InboundEvent`。`agent/core/channel/baseChannel.py` 的 `BaseChannel.bind_gateway` 由 `Gateway.register_channel` 调用。之后 `BaseChannel.send_gateway` 调用 `Gateway.submit`。`submit` 只做 `MessageBus.publish_inbound`。平台字段如何变成 `InboundEvent`，以及 `deliver_to_OutboundEvent` 如何发给各个平台，不在本文展开。

还有两条不经过 `send_gateway` 的入站：

- `agent/main.py` 的 `_run_cli` 用 `CliChannel.parse_to_InboundEvent` 得到事件，再调用 `Gateway.ask`。
- `FrontierHttpServer` 的 `POST /api/chat` 用已注册的 `FrontierChannel.parse_to_InboundEvent`，再 `Gateway.ask`。`POST /api/reset` 把正文改成 `"/new"` 后同样 `ask`。
- `agent/core/cron/scheduler.py` 的 `CronScheduler._submit` 直接 `Gateway.submit(InboundEvent(...))`。`Gateway` 的处理函数不区分这是定时任务还是邮件；调度器模块注释写明它只看到普通 `InboundEvent`。调度器会换成新的 `thread_id` 并带上 `channel_prompt`。邮件那条还会带 `metadata["toolset"]="notify"`。

`ask` 仍把事件放进同一条入站队列。它先生成 `correlation_id`（`uuid.uuid4().hex`）写进 `event.metadata`，在 `_reply_waiters` 里放一个 `Future`，然后 `submit`。默认等待 `GatewayConfig.ask_timeout`（120 秒）。出站线程按 `correlation_id` 把 `OutboundReply` 设进这个 `Future`。超时返回的 `OutboundReply.text` 为空，`metadata["error"]` 为 `"等待 Agent 回复超时"`。

入站线程 `_inbound_dispatch_loop`（线程名 `gw-in-dispatch`）调用 `MessageBus.next_inbound`。取到事件后用 `build_session_key(event.source, agent_id=self.agent_id)` 得到键，再 `_schedule`。`agent_id` 来自构造时传入的 `AgentLoop.agent_id`；`AgentLoop` 使用 `LoopConfig.agent_id`，默认 `"main"`。取不到该属性时 `Gateway` 用 `"main"`。

`build_session_key` 的拼接在 `agent/core/gateway/session_key.py`：

- 主体：`agent:{agent_id}:{channel}:{chat_type}:{chat_id}`
- `chat_type` 为 `dm` 或 `group` 且 `user_id` 有值时，再追加 `user:{user_id}`
- `thread_id` 有值时再追加 `thread:{thread_id}`

同一 `session_key` 的任务按到达顺序串行，不同键可以同时占线程池里的不同 worker。排队中的任务只留在 `_pending` 的 `deque` 里，不占 worker。当前键的任务在 `_run_job` 结束后才 `_submit` 下一个。

普通入站的 worker 是 `_process_inbound`：调用 `_handle`，再 `MessageBus.publish_outbound`。`_handle` 对去掉首尾空白后的正文做短路：

- `"/help"`：直接回复 `_HELP_TEXT`（`"可用命令：/new 或 /reset 新开会话；/help 查看帮助。其他内容直接对话。"`），不读不写会话库，不进入 `AgentLoop`。
- `"/new"` 或 `"/reset"`：`_session_for` 之后 `store.close_and_reset`。存储方法返回后，若构造时给了 `on_session_end`，用 `reset.closed_session` 调用它。回复文本为 `已新开会话 session_id={新 session_id}`。
- 其他正文：`_run_turn`。

`_session_for` 用 `build_memory_scope(event.source)` 得到 `IdentityScope`，再 `store.get_or_create(session_key, scope=scope, channel=event.source.channel, author_id=event.source.user_id or "")`。`build_memory_scope` 在 `agent/core/memory/memory_scope.py`：`chat_type=="dm"` 时 `tenant_id` 为渠道名，`user_id` 为 `source.user_id`，缺省则是 `chat:{chat_id}`；其他 `chat_type` 时 `tenant_id` 为 `"{channel}:chat:{chat_id}"`，不设置 `user_id`。`IdentityScope.scope_kind` 在有 `user_id` 时为 `"personal"`，否则为 `"group"`。`scope_key` 列写入的是 `storage_key`，即身份四字段 JSON 的 SHA-256。该函数不读取 `thread_id`。因此调度器换掉的 `thread_id` 会改变 `session_key`，从而 `get_or_create` 落到另一个会话行，scope 列仍按上面的规则。

`_run_turn` 是交给 `AgentLoop` 的唯一路径（计划步骤也复用它，见下）。顺序是：

1. 再次 `_session_for`。`event.metadata` 里若有 `toolset`，且调用方没有传入 `assembly_policy`，则构造 `AssemblyPolicy(toolset=该字符串)`。
2. `build_user_message(event)` 做成 `Message`。`agent/core/building_messages.py` 写明 `channel_prompt` 不进这条消息。计划步骤会再往 `user_msg.metadata` 写入 `source_type="system_injected"` 和 `origin="action_plan"`。
3. 若构造时注入了 `MemoryContextLoader`（字段 `_memory_context`），调用 `freeze(scope, session_id=session.session_id, query=event.text or "")`。`persist` 用默认值 `True`。返回值是 `MemorySnapshot`。未注入时快照为 `None`。`gateway.py` 模块说明写：memory_context 为空时只是不冻结 `MemorySnapshot`。
4. 调用 `AgentLoop.run_turn(session, user_msg, memory_snapshot=snapshot, memory_scope=scope, ephemeral_prompt=event.channel_prompt, assembly_policy=assembly_policy)`。返回 `TurnResult`：`final_text`、`session_id`、`turn_id`、`completed`、`interrupted`、`error`。循环内部如何调用模型和工具，本文不展开。循环会就地改这份 `session` 的 `messages` 和 `tool_calls`。
5. `completed` 为真时，出站正文用 `result.final_text`；否则用 `result.error`，空则用 `_FAILURE_TEXT`（`"处理失败，请稍后重试。"`）。`run_turn` 抛异常时：若用户消息还不在 `session.messages` 里就先 `add_message`；造一条 `completed=False` 的 `TurnResult`，`turn_id` 用 `user_msg.trajectory_id`，没有则 `uuid.uuid4().hex[:12]`；出站正文改为 `_FAILURE_TEXT`。
6. 未完成时，`_mark_failed_turn_messages` 把 `seq_id` 大于用户消息的消息标成 `status="failed"`、`metadata["origin"]="failed_turn"`；`_append_gateway_error` 再追加一条助手消息，`status="failed"`、`metadata["origin"]="gateway_error"`，正文是上面的失败文本。
7. 若注入了 `perception_trace`，用 `perception_trace.get(result.turn_id)` 取进程内的本轮 trace。有则 `model_dump(mode="json")` 放进 `TurnRecord.perception_trace`，并把 `input_token_count`、`output_token_count` 抄到 `TurnRecord`。没有 trace 时这两项为 `None`，`perception_trace` 字段为 `None`。
8. `store.commit_turn(session, turn, scope=scope)`。成功则 `perception_trace.finish(result.turn_id)`，并调用 `on_turn_committed(turn)`。`finish` 的注释写明只在数据库提交完整轮次之后调用。hook 自己的异常只记日志，回复仍返回。`commit_turn` 失败时回复仍返回，`metadata["persistence_error"]` 为异常字符串；若本轮 `tool_calls` 里存在 `turn_id` 等于该 `turn_id`、`tool_name=="memory_edit"` 且 `pending_mutation` 不为空的调用，正文改成 `"记忆写入失败，本轮修改未保存。请重试。"`，`metadata["error"]="memory_write_failed"`。
9. `_reply` 做成 `OutboundReply`：正文、原来的 `source`，以及 `correlation_id`、`turn_id`、`session_id`、`session_key`。未完成且 `result.error` 有值时带上 `error`。

`_process_inbound` 若在 `_handle` 之外捕获到异常，不执行上面的 `commit_turn`，出站正文为 `_FAILURE_TEXT`，`metadata["error"]` 为异常字符串，然后仍然 `publish_outbound`。

出站线程 `_outbound_dispatch_loop`（`gw-out-dispatch`）从 `MessageBus.next_outbound` 取回复：

1. 有 `correlation_id` 就唤醒 `ask` 的等待者，并从 `_reply_waiters` 移除。
2. `reply.text.strip()` 等于 `agent/core/prompt/wake.py` 的 `silent_reply`（`"[NO_NOTIFY]"`）时，不再投递，也不发布事件。
3. 用 `reply.source.channel` 查 `_channels`。没有匹配渠道时只打警告日志。
4. 有渠道则调用 `channel.deliver_to_OutboundEvent(reply)`，并把该渠道 `status["outbound_event_count"]` 加一。成功后 `self.events.publish` 一条 `LoopEvent`，`type="outbound_reply"`，`data` 含 `channel`、`text_preview`（正文前 300 字）、`error`。投递抛异常时 `error_count` 加一，不发布这条事件。

`Gateway` 类没有调用 `EventBus.subscribe`。它只在投递成功后 `publish`。`build_runtime` 把同一个 `EventBus` 实例传给 `Gateway` 和 `AgentLoopTrace`。因此 SSE 订到的队列里不只有 `outbound_reply`；其他 `LoopEvent` 由共用这条总线的组件发布。`EventBus` 本身的队列实现不在本文展开。转发方式在 `FrontierHttpServer._handle_sse`：`gateway.events.subscribe()` 得到队列，写成 `data: {LoopEvent JSON}\n\n`；`ObservabilityConfig.sse_heartbeat`（15 秒）内没有事件就写 `: ping`；连接断开时 `unsubscribe`。

计划入口在 `Gateway.create_plan` / `Gateway.run_plan`。`_action` 为 `None` 时两者都抛 `ValueError("计划执行需要 action")`。`create_plan(plan, source)` 用 `build_memory_scope(source)` 后调用 `ActionRuntime.create_plan(plan, scope_key=scope.storage_key, actor_id=scope.user_id or "", agent_id=self.agent_id)`，把返回值原样返回。`run_plan(plan_id, source)` 先 `build_session_key`，再把回调交给 `ActionRuntime.run_plan`。回调参数是 `(step, segment, prompt, policy)`。回调用 `prompt` 和原来的 `source` 造 `InboundEvent`，经 `_schedule` 在该 `session_key` 上执行 `_run_turn`（带上该 `policy` 和 `action_plan` 元数据），阻塞到这份 `OutboundReply` 返回。这条路径不进入 `MessageBus`，也不经过 `/help`、`/new`、`/reset` 短路。`agent/main.py` 和 `build_runtime` 不调用这两个方法。仓库里 `tests/action/test_plan_chain.py` 的 `test_rejected_artifact_stops_chain_and_resume_skips_accepted_segment` 调用 `runtime.gateway.run_plan`。`Gateway.create_plan` 没有仓库内调用点；该测试调用的是 `ActionRuntime.create_plan`。注释写「显式计划入口在 Loop 外调度」。代码和注释里没有另作说明生产进程由谁调用。

`Gateway.run_plan` 每个步骤仍走 `_run_turn`，因此仍会 `freeze`、`run_turn`、`commit_turn`。计划器如何使用返回的 `OutboundReply`，属于 action，不在本文展开。

### 内部逻辑和组成部分

`Gateway.__init__` 保存调用方注入的对象，并自己创建运输和排队结构：

- `loop`：`AgentLoop`。每轮不变的模型、感知、工具在 Loop 构造时已经注入。
- `store`：会话存储。参数没有类型标注。`build_runtime` 传入的是 `RuntimeStorage.sessions`，即 `SqliteSessionStore`。
- `bus`：新建的 `MessageBus`，不从外部注入。
- `events`：传入的 `EventBus`；未传入则自己 `EventBus()`。`build_runtime` 传入与 Loop trace 共用的那一个。
- `_memory_context`：`MemoryContextLoader` 或 `None`。`build_runtime` 在 `config.use_memory` 为真时传入 `memory.context`。
- `on_session_end` / `on_turn_committed`：可选钩子。`build_runtime` 在 `Gateway` 构造之后把它们设成 `AgentRuntime.on_session_end` 和 `AgentRuntime.on_turn_committed`。
- `_action`：`ActionRuntime` 或 `None`。由 `config.use_action` 决定。`use_action` 为真时，`agent/core/action/bootstrap.py` 还会 `storage.sessions.attach_action_commit_hook`。这是存储对象上的钩子，`Gateway` 不直接调用它。
- `perception_trace`：`PerceptionTrace` 或 `None`。装配时与 Loop 共用同一个实例。
- `describe_agent`：`build_runtime` 事后设为 `AgentRuntime.describe`。
- `_channels`：`channel.name` 到 `BaseChannel`。
- `_executor`：`ThreadPoolExecutor`，`max_workers=max(1, workers)`，线程名前缀 `gw-in`。`workers` 默认 2，与 `RuntimeConfig.workers` 默认 2 一致。
- `_pending`：键存在表示该 `session_key` 有任务在执行或即将执行；值是后续 `(job, future)`。
- `_running` / `_closed`：调度循环和拒绝新任务的标志。

`MessageBus` 是同一进程里的两条 `queue.Queue`，经 `_BusQueue` 包装。`publish_inbound` / `next_inbound` 运送 `InboundEvent`；`publish_outbound` / `next_outbound` 运送 `OutboundReply`。`maxsize` 默认 0，即不限制长度。`close` 向两侧放入 `None`。消费循环把 `None` 当作结束。模块注释写明各 Channel 只 put，不碰 Session 和 Loop，Gateway 是消费者和出站生产者。注释还写：若要分布式，把内部 Queue 换成 Redis List，接口可以不变。当前代码只有 `queue.Queue`，没有 Redis 实现。

`session_key.py` 是会话键的唯一实现点（模块文档字符串）。`parse_session_key` 按冒号拆开，要求至少 5 段、首段为 `agent`、第 4 段为 `dm` / `group` / `thread`，其后成对的 `user` / `thread`。还原后再 `build_session_key` 比对，不一致或无法唯一还原时返回 `None`。文档字符串写明 `chat_id` 含冒号时无法唯一还原。调用点：`CronScheduler._fire`、`agent/core/cron/schedule_tool.py` 的 `ScheduleTool` 在登记前解析当前 `session_key`。解析失败时调度器抛 `ValueError`。`ScheduleTool` 如何拒绝 frontier / cli，属于 cron，不在本文展开。

`FrontierHttpServer` 是 `ThreadingHTTPServer`，`daemon_threads=True`。它不实现第二套会话逻辑，请求都转到已经启动的 `Gateway` 或只读存储。每个请求先 `_authorized`：带 `Origin` 且不在 `allowed_origins` 则 403；配置了 `api_token` 则要求 `Authorization: Bearer <token>`，比较用 `hmac.compare_digest`。`host` 不是 `127.0.0.1`、`localhost`、`::1` 且没有 `api_token` 时，构造函数抛 `ValueError`。模块注释写明这是操作者接口，body 里的 `user_id` / `chat_id` 由调用方指定。

路由：

- `GET /api/status`：`Gateway.status`。
- `GET /api/sessions`：`store.list_sessions`。
- `GET /api/events`：上一节的 SSE。
- `POST /api/chat`、`POST /api/reset`：上一节的 `ask`。chat 在 `text` 为空时 400，不调用 `ask`。frontier 渠道未注册时 500。
- `/api/debug/memory/session|sessions|turns|turn|trace|context`、`/api/debug/tables`、`/api/debug/tables/rows`、`/api/debug/traces/modules`、`/api/debug/traces`：`enable_memory_debug` 为假时 404。这些处理函数只读。

`Gateway.status` 返回 `agent_id`、`running`、各渠道 `status`、总线两侧 `qsize`、`busy_sessions`（`_pending` 的键数）和 `queued`（各 deque 长度之和）、`store.list_sessions()`、`memory_enabled`（`_memory_context is not None`），以及 `describe_agent()` 的 `model`、`tools`、`skills`。未设置 `describe_agent` 时，`model` 取 `loop.model.name`，缺省 `"unknown"`，工具和技能为空元组。

`trace_modules.py` 给调试页提供固定形状的只读列表。`list_modules` 返回两个已注册模式：`perception`、`memory`，都标记 `persisted=True`。`list_traces` 按模式调用 `_read_perception` 或 `_read_memory`，数据库路径取 `observe_databases["agent"]`，用 `open_readonly` 打开。`agent/main.py` 的 HTTP 模式把 `observe_databases` 设为 `{"agent": runtime.storage.db.path}`。

`register_channel` 覆盖同名渠道并 `bind_gateway`。`unregister_channel` 取出后 `unbind_gateway`。`agent/core/channel/registry.py` 的 `autostart_channels` 在凭据和依赖满足时 `register_channel` 再 `channel.start()`；启动失败则 `stop` 并 `unregister_channel`。

`start` 在尚未运行时把 `_running` 设为真，并启动上面两条 daemon 线程。`stop` 把 `_running` 和 `_closed` 设为假/真，对每个渠道调用 `stop`，`bus.close()`，join 调度线程最多 2 秒，再 `_executor.shutdown(wait=False)`。线程池已关闭后，`_submit` 把该键上尚未执行的 `Future` 设为 `RuntimeError`。`_run_job` 发现 `_closed` 时同样以 `RuntimeError("gateway 已停止")` 结束当前任务。`AgentRuntime.stop` 先停调度器，再 `gateway.stop()`。

`AgentRuntime.on_turn_committed`：`memory` 为 `None` 时直接返回。否则 `memory.reviewer.notify(turn)`，并 `EnvironmentSnapshotter.capture(session_id, turn_id, cwd, model_name=None, system_prompt_path, tool_schemas, skill_versions)`。两处异常各自记日志。`on_session_end`：`memory` 不为空时 `memory.reviewer.notify(session)`。reviewer 如何提炼，不在本文展开。

### 什么时候被加载

Python 模块在被导入时加载。生产路径是 `agent/core/runtime.py` 的 `build_runtime` 导入 `Gateway`，以及 `agent/main.py` 在 HTTP 模式导入 `FrontierHttpServer`。`agent/core/gateway/__init__.py` 导入就会连带加载 `http_api`。

实例只在 `build_runtime` 里构造一次：`Gateway(loop=loop, store=storage.sessions, memory_context=..., workers=config.workers, event_bus=events, action_runtime=action, perception_trace=perception_trace)`。紧接着登记钩子和 `describe_agent`，并 `register_channel(FrontierChannel())`。此时调度线程还没启动。

`AgentRuntime.start` 在 action 的 `recover`（仅 `use_action`）之后调用 `gateway.start()`，然后才启动 cron 调度器和 memory reviewer。`agent/main.py` 的 `_run_http` 与 `_run_cli` 都调用 `runtime.start()`，并调用 `autostart_channels(gateway)`。

HTTP 模式另外 `start` 名为 `frontier` 的渠道，再构造 `FrontierHttpServer` 并 `serve_forever`。端口默认 8000。CLI 模式不构造 HTTP 服务；它再 `register_channel(CliChannel())` 并 `cli.start()`，回复使用 `ask` 的返回值。`CliChannel.deliver_to_OutboundEvent` 是空操作。`FrontierChannel.deliver_to_OutboundEvent` 的注释写明 HTTP 同步链路已由 `ask` 把回复带回前端，该方法只记账：`metadata` 里有 `error` 时把该渠道 `error_count` 加一并打警告日志，否则按正文前 80 字打信息日志。HTTP 响应正文来自 `ask` 的返回值。`build_runtime` 在两种模式都会注册 `FrontierChannel`，CLI 模式不会调用它的 `start`。

`MessageBus` 随 `Gateway.__init__` 创建，没有单独的加载入口。

### 什么时候更新

进程活着的时候，`Gateway` 这个对象不会重新构造。代码和注释里没有热重载或重新读取配置来替换已启动 `Gateway` 的说明。`workers`、`loop`、`store`、`event_bus` 在构造时固定。

运行中会变的状态：

- `register_channel` / `unregister_channel` 改变 `_channels`。`autostart_channels` 和 `stop` 会走这两条路径。
- `start` 把 `_running` 设为真并拉起两条调度线程；重复 `start` 直接返回。
- 每条入站改变 `_pending`。任务结束且该键队列空时，键从 `_pending` 删除。
- `ask` 在等待期间占用 `_reply_waiters` 的一项，返回或超时后在 `finally` 里移除。出站线程也可能先 `pop` 掉同一项。
- 会话行的更新时机见第 2 节：新键的 `get_or_create`、每轮 `commit_turn`、`/new` 与 `/reset` 的 `close_and_reset`。
- `stop` 之后 `_closed` 为真，总线收到结束信号，调度线程退出。已经在队列里、还没提交进已关闭线程池的任务以异常结束。内存里的 `_pending` 不写入数据库，进程退出后丢失。已 `commit_turn` 的会话下次 `get_or_create` 再从 SQLite 装回。

`FrontierHttpServer` 的 `api_token`、`allowed_origins`、`enable_memory_debug`、`observe_databases` 在构造时固定。`main` 里 debug 开关默认开启，可用 `--no-enable-memory-debug` 关掉。

## 2. 什么内容落到数据库

`Gateway`、`MessageBus`、`session_key.py`、`http_api.py` 都不执行 SQL，也不导入 sqlite 模块。写库发生在 `Gateway` 调用的 `store` 方法里。装配路径上这个对象是 `agent/core/storage/sqlite/session_store.py` 的 `SqliteSessionStore`。下面的列名以迁移后的表和这些写入函数里的 `INSERT` / `UPDATE` 为准。`agent/core/storage/sqlite/schema/001_runtime.sql` 声明时间列为 UTC Unix 毫秒；`schema/010_storage_contract.sql` 把 `payload_json` 改名为 `session_json` / `turn_json` / `message_json` / `tool_call_json`，把 `turns.completed_at` 改名为 `finished_at`，把 `turns.error_code` 改名为 `error_text`。`schema/022_tool_call_columns.sql` 把工具事实拆成独立列，并删除 `tool_call_json` 与 `trajectory_id`。`schema/005_memory_cleanup.sql` 删除了 `tool_calls.workspace_card_id` 和 `tool_calls.provenance_json`。

`agent/core/gateway/` 没有调用 `agent/core/storage/sqlite/trace_store.py` 的 `put_trace` 或 `SqliteTraceStore.put`。`traces` 和 `trace_items` 没有 Gateway 这条路径上的插入。`trace_modules._read_memory` 只通过 `SqliteTraceStore._get_with_conn` 读取已有的 `module='memory'` 行。

请求路径上的 `MemoryContextLoader.freeze` 使用默认 `persist=True`。`MarkdownDocuments.read` 登记 `memory_documents` 的 `document_id/scope_key/user_id/type/path/content_hash/last_loaded_at`，并在有效内容首次出现或改变时向 `memory_document_versions` 追加 `document_id/revision/content/content_hash/actor/reason/source_ref/created_at`。Policy、Project、User 文档都按文档独立留存历史；重复加载不追加。Loader 的注册表调用复用相同文档 ID。调试接口 `/api/debug/memory/context` 使用 `persist=False`，不修改登记或版本。

### 落了哪些内容、字段是什么

`SqliteSessionStore._upsert_session` 写入 `sessions`。`INSERT` 列：

- `session_id`、`session_key`、`scope_key`、`channel`
- `last_active_at`（`milliseconds(...)`，由 `Session` 上的秒级浮点转换）
- `session_json`：`Session.model_dump` 去掉 `messages`、`tool_calls`、`context_anchor`、`context_verdicts` 后的 JSON。模型字段还包括 `summary`、`session_key`、`status`、`author_id` 和创建/更新时间。消息和工具调用在各自的表里。Anchor 写入 `session_anchors`，定案写入 `admission_verdicts`。

`is_current` 不在这条 `INSERT` 里，新行使用 schema 默认值 1。`ON CONFLICT(session_id)` 只更新 `last_active_at`、`session_json`。已有行的 `scope_key` 或 `session_key` 与本次不一致时，`_upsert_session` 抛 `SessionIntegrityError`，不更新。`get_or_create` 另外检查：当前行（`session_key` 且 `is_current=1`）的 `scope_key` 必须等于请求 scope，否则抛 `SessionIntegrityError`，不插入新行。同一事务里，合法 `Anchor` 替换 `session_anchors` 的当前行；损坏的 Anchor 字典跳过、不让提交失败。`admission_verdicts` 按当前 `context_verdicts` 整表替换，空映射则删光该会话的定案。

`close_and_reset` 在同一写事务里把被关闭的那一行 `UPDATE sessions SET is_current=0`。关闭前会把内存中的 `Session.status` 改成 `"completed"` 再 `_upsert_session`。新会话再次 `_upsert_session`，`is_current` 仍靠默认值 1。部分唯一索引 `uq_sessions_current` 保证同一个 `session_key` 同时只有一行 `is_current=1`。

`commit_turn` 调用 `agent/core/storage/sqlite/execution_store.py` 的 `insert_turn`。`turns` 的 `INSERT` 列：

- `turn_id`、`session_id`、`sequence_no`、`status`
- `started_at`、`finished_at`、`error_text`、`turn_json`、`created_at`
- `input_token_count`、`output_token_count`

`sequence_no` 为该 `session_id` 当前 `MAX(sequence_no)+1`，没有旧行时从 0 开始。`status` 由写入函数决定：`interrupted` 为真则为 `"interrupted"`，否则 `completed` 为真则为 `"completed"`，否则 `"failed"`。`error_text` 来自 `TurnRecord.error`。`created_at` 与 `finished_at` 都写成 `finished_at` 的毫秒值。`turn_json` 是 `TurnRecord.model_dump_json()`，含 `turn_id`、`session_id`、`scope`、`user_message_id`、`assistant_message_ids`、`tool_call_ids`、`started_at`、`finished_at`、`completed`、`interrupted`、`error`、`perception_trace`、`input_token_count`、`output_token_count`。JSON 里的时间仍是 `Gateway` 用 `time.time()` 得到的秒。同一 `turn_id` 已存在且 JSON 内容一致时，`insert_turn` 直接返回旧 `sequence_no`；内容不一致抛 `AuditConflictError`。这条 `INSERT` 不写 `environment_json`。

`insert_session_facts` 写 `messages` 和 `tool_calls`。`messages` 列：`message_id`、`session_id`、`turn_id`、`seq_id`、`role`、`content_text`、`source_type`、`created_at`、`message_json`。`message_json` 是整条 `Message` 的 JSON。`turn_id` 列仅在该消息属于这一轮时写入：消息 id 等于 `TurnRecord.user_message_id` 或落在 `assistant_message_ids` 里，或者消息的 `tool_call_ids` 与这一轮的 `tool_call_ids` 相交。`close_and_reset` 调用 `insert_session_facts(conn, closed, None)` 时，这个关联集合为空，新插入行的 `turn_id` 列为 SQL `NULL`。已存在且 payload 相同的行被跳过；payload 不同抛 `AuditConflictError`。

`source_type` 由 `insert_session_facts` 从消息推导，与计划步骤写进 `metadata["source_type"]` 的字符串不是同一套规则：

- `metadata["origin"]=="gateway_error"` → `gateway_generated`
- `metadata["origin"]=="failed_turn"` → `failed_turn_partial`
- 其余按 `role`：`user` → `user_authored`，`assistant` → `assistant_authored`，`tool` → `tool_observed`，`system` → `system_injected`，其他 role 也是 `system_injected`

因此计划步骤那条用户消息的列 `source_type` 仍是 `user_authored`；`system_injected` 和 `action_plan` 留在 `message_json` 的 metadata 里。代码和注释里没有另作说明这两处 `source_type` 为何不一致。

`tool_calls` 列：`tool_call_id`、`session_id`、`turn_id`、`tool_name`、`status`、`created_at`、`provider_tool_call_id`、`readback_reference`、`error_text`、`effect_state`、`finished_at`、`duration_ms`、`arguments_json`、`result_json`。回注文本在 `result_json.text`。`turn_id` 仅当该 `tool_call_id` 在 `TurnRecord.tool_call_ids` 中时写入，否则为 `NULL`（`close_and_reset` 传 `turn=None` 时同样为 `NULL`）。加载后填回 `ToolCall.turn_id`。

`commit_turn` 在同一写事务里还会调用存储层的其他写入。`RuntimeStorage` 构造 `SqliteSessionStore` 时总是传入 `review_scheduler` 和 `card_mutator`。

- 用户消息 `metadata["memory_exposures"]` 的每一项调用 `SqliteMemoryCardDecisions.record_exposure`。其 `INSERT` 列是 `memory_card_decisions` 的 `id`、`scope_key`、`card_id`、`card_revision`、`decision_type`（固定 `'usage'`）、`turn_id`、`model_key`、`result_json`、`dedupe_key`、`created_at`。`judged_at` 和 `counted_at` 不在这条 `INSERT` 里。卡片种类不符或修订对不上时该方法返回，不插入。随后对 `decision_type='usage'` 且 `judged_at IS NULL` 的不同 `model_key` 各调用 `enqueue_job`。
- `_review_scheduler` 不为空时调用 `SqliteMemoryReviewScheduler.record_turn`。仅 `turn.completed` 且未 `interrupted`、并且 `memory_review_turns` 尚无该 `turn_id` 时插入。列：`turn_id`、`scope_key`、`ordinal`、`batch_job_id`（先写 `NULL`）、`created_at`。`schema/002_memory_cycle.sql` 定义该表。未安排行数达到 `MemoryScheduleConfig.batch_turns` 且 `automatic` 为真时，`flush_scope` 再入队并回填 `batch_job_id`。`close_and_reset` 在调度器存在时用 `trigger_type='reset'` 调用同一次 `flush_scope`。
- `_review_scheduler` 为空时，`commit_turn` 改走 `enqueue_job`，`job_type='memory.extract'`，`job_id` 等于 `turn_id`，`input` 含 `turn_id`、`from_turn_no`、`to_turn_no`、`trigger_type='turn_committed'`。装配路径上的 `RuntimeStorage` 传入了调度器，不走这个分支。
- `enqueue_job`（`agent/core/storage/sqlite/job_store.py`）插入 `jobs` 的列：`id`、`job_type`、`handler_version`、`session_id`、`turn_id`、`dedupe_key`、`input_hash`、`input_json`、`status`（`'pending'`）、`created_at`、`available_at`。`revision` 和 `attempt_count` 用 schema 默认 1 和 0。相同 `dedupe_key` 且输入一致时不再插入。提炼批次的 `input` 为 `scope_key`、`turn_ids`、`trigger_type`。反馈作业的 `job_type` 为 `memory.feedback`，`input` 为 `turn_id` 和 `model_key`。

`turn.completed` 且未 `interrupted` 时，对本轮成功的 `memory_edit` 且带 `pending_mutation` 的工具调用，`commit_turn` 调用 `_card_mutator.apply`。装配对象是 `SqliteMemoryCardMutationService`。具体表和列在该服务中，本文不按 memory 内部展开。`_action_commit_hook` 不为空时，同一事务依次调用 `before_commit`、可能的 `record_mutation`、`finish_turn`。`use_action` 为真时这个钩子是 `ActionTurnCommitHook`。action 账本的列不在本文展开。

`commit_turn` 成功之后，`Gateway` 调用 `on_turn_committed`。在 `use_memory` 为真时，该钩子里的 `EnvironmentSnapshotter.capture` 最终调用 `SqliteExecutionStore.put_environment`，`UPDATE turns SET environment_json=? WHERE turn_id=?`。`Gateway` 不直接执行这句 SQL。`use_memory` 为假时钩子立刻返回，不写 `environment_json`。已有且 JSON 不同的快照会抛 `AuditConflictError`。

`Gateway` 不调用 `SqliteSessionStore.archive`。`/new` 与 `/reset` 走 `close_and_reset`。

### 什么时候落库、为什么落库

`get_or_create` 在每次 `_session_for` 时执行：普通轮次的 `_run_turn` 开头，以及 `/new`、`/reset` 进入 `close_and_reset` 之前。当前键没有 `is_current=1` 的行时才插入 `sessions`。`gateway.py` 把这一步写成按 `session_key` 寻找上下文。已有行只被装入内存，不在这一步刷新 `last_active_at`。

`commit_turn` 在 `_run_turn` 末尾，成功轮次和失败轮次都会调用。`_run_turn` 的文档字符串写：冻结 Memory、执行 Turn、原子提交事实；Turn 内异常也按失败轮次落库。`agent/core/agent_loop.py` 模块说明写：Loop 不写磁盘，持久化是 Gateway/Store 的事。`execution_store.py` 模块说明写：提交时机仍由 Gateway 决定。`session_store.commit_turn` 的文档字符串写：同一事务提交 Session、Turn、事实和待审 outbox。`Gateway` 在 `commit_turn` 成功之后才 `perception_trace.finish` 和 `on_turn_committed`；注释写提交失败则不启后台提炼。失败轮次仍提交，是为了留下用户消息、`gateway_error` 助手消息，以及标了 `failed_turn` 的部分消息。`commit_turn` 抛错时，`Gateway` 仍把模型回复返回给调用方，并用 `persistence_error` 标明没落上。代码注释写的是「提交失败不丢模型回复」。

`close_and_reset` 只在正文恰好为 `/new` 或 `/reset` 时调用，包括 HTTP `POST /api/reset` 改写成的 `"/new"`。注释写：事务 commit 成功后才对 `closed_session` 触发 `on_session_end`。存储方法返回即表示该写事务已结束。被重开的行若已经不是当前行，抛 `SessionIntegrityError`，由 `_process_inbound` 变成失败回复，不会在 `Gateway` 里再写一次。

`memory_review_turns` 和 `memory.extract` 作业是 `commit_turn` / `close_and_reset` 调用调度器的结果。调度器模块说明写：按 scope 攒批，在固定数量或重置/退出时创建作业，只安排 turn id。`memory_card_decisions` 的 usage 行和 `memory.feedback` 作业也在 `commit_turn` 的同一事务里。`session_store.py` 注释写：曝光与事实、卡片编辑和反馈 outbox 同事务提交，避免崩溃留下孤立计数；已曝光卡片在所有终态轮次落库后评估，失败轮次也保留局部执行证据。

`perception_trace` 放进 `turn_json`，是因为 `TurnRecord` 的字段注释把它定义为可持久化的投影，`trace_modules._PERCEPTION_NOTE` 写明单轮指标在 `turns.turn_json`。滚动窗口的 p95 / p99 只留在 `PerceptionTrace` 进程内，`finish` 不写 SQLite。`input_token_count` 与 `output_token_count` 既在列上又在 `turn_json` 里。代码和注释里没有另作说明为什么两处都放。

`channel_prompt` 不进 `messages`。`InboundEvent` 的字段说明和 `build_user_message` 都写明它只在当次交给 Loop 的 `ephemeral_prompt`。

`/help` 不落库。`ask` 的超时返回值不落库；超时后入站任务若仍在跑，会按正常路径 `commit_turn`。`MessageBus` 的队列、`_pending`、`_reply_waiters`、`EventBus` 的订阅队列都不落库。

### 什么时候被读出来用

请求路径上的读在 `get_or_create`：找到 `is_current=1` 的 `session_id` 后，`_load_session` 读 `sessions.session_json`，再按 `seq_id` 读 `messages.message_json`，按 `created_at, tool_call_id` 读 `tool_calls` 的独立列，装成 `Session` 交给 `AgentLoop.run_turn`。这是历史消息进入下一轮的路径。`close_and_reset` 也先靠 `get_or_create` 拿到当前 `Session`，并读当前 `session_id` 以确认它仍是该键的当前行。

`Gateway.status` 和 `GET /api/sessions` 调用 `list_sessions`：只读 `is_current=1` 的行，字段为 `session_key`、`session_id`、`channel`、`author_id`、`last_active_at`（毫秒除以 1000）、`message_count`。按 `last_active_at` 降序。这份列表不装消息正文。

调试接口在 `enable_memory_debug` 为真时读：

- `/api/debug/memory/session`：有 `session_id` 则 `get_session`，否则用查询参数造 `SessionSource`，`build_session_key` 后 `find`。返回会话身份和内存对象上的消息、工具调用观察载荷。找不到时消息数组为空。
- `/api/debug/memory/sessions`：`list_debug_sessions(scope_key=scope.storage_key)`，含已经 `is_current=0` 的行，并带 `turn_count`、`message_count`。
- `/api/debug/memory/turns`：`store.executions.list_turns(session_id)`，读 `turns` 及消息数、工具数，并从 `turn_json` 取出是否有 v2 `perception_trace`。
- `/api/debug/memory/turn`：`executions.get_turn(turn_id)`，读该轮 `turns` 行、`messages.message_json`、`tool_calls`，以及 `turn_json` 里的 `perception_trace` 和 `environment_json`。
- `/api/debug/memory/trace`：优先用已落库的 `perception_trace`；没有则用进程内 `perception_trace.get` 或 `latest`。返回所选迭代的状态、质量指标和原始 API usage；没有全文上下文。另附带 `perception_trace.snapshot()` 的质量窗口。窗口数据不来自 SQLite。
- `/api/debug/memory/context`：再调用一次 `freeze(..., persist=False)`，把快照放进 HTTP 响应。`persist=False` 时 `MemoryContextLoader` 不调用文档注册表的 `register`。
- `/api/debug/tables` 与 `/api/debug/tables/rows`：`list_catalog` / `read_table_page`，只读 `observe_databases` 里的库。
- `/api/debug/traces/modules` 不访问数据库。`/api/debug/traces` 按模式读：`perception` 只读 `turns.turn_json` 里的 v2 质量摘要，不查询或拼接消息正文；`memory` 读 `traces` 与 `trace_items`。过滤项来自只读查询：perception 用 `anchor_status`，memory 用 `traces.operation`。

`parse_session_key` 不读数据库。它只解析字符串。调度器用解析结果构造下一次 `InboundEvent`。

## 3. 这个模块为什么出现

### 出现的理由

`agent/core/gateway/__init__.py` 把这个包定义成进程内消息枢纽：Channel 注册、总线调度、会话串行、斜杠命令。`gateway.py` 模块说明把四件事放在一起：渠道注册、`MessageBus` 进出、`build_session_key` 加 `SessionStore` 找上下文、同一 `session_key` 串行而不同键并行。

渠道不能自己调用 `AgentLoop`，是这几处边界一起规定的结果。`BaseChannel` 模块说明写：平台解析只在 Channel，出站投递只在 Channel，Channel 不碰 Session、Loop 和模型，事件经 `send_gateway` 进入总线。`MessageBus` 模块说明写：Channel 只 put，Gateway 是唯一枢纽。`AgentLoop` 模块说明把落盘划给 Gateway/Store，Loop 只往 `EventBus` 发观测事件。斜杠命令在 `Gateway._handle` 短路，文档字符串写明不进 Loop。同一会话的串行队列也在 `Gateway._schedule`，不在 Channel 里。`ask` 与 `submit` 共用入站队列，HTTP 和 CLI 的同步返回靠出站侧的 `correlation_id`，这样同步调用和渠道异步 `submit` 是一条处理路径。`gateway.py` 写：所有请求走同一提交路径。计划步骤是例外，它们跳过总线，直接 `_schedule` + `_run_turn`，注释写明这是 Loop 外的显式计划入口，每段仍复用正常持久化 turn。

`build_runtime` 的注释把 Gateway 放在 Loop 之后：Loop 负责感知、工具和 skill；Gateway 负责拉起 Loop、按 channel 信息做会话，并用 store 取字段。`main.py` 的说明把运行方式收成 HTTP 或 CLI，两者都先 `build_runtime` 再 `start` Gateway。

代码和注释里没有另作说明「为什么不用进程外的网关产品」。`MessageBus` 只把 Redis List 写成将来替换队列的一种做法，当前仓库没有这份实现。

### 和同类别实现为什么选它

这里的同类别是本仓库里已经分开的三块：`MessageBus`、`FrontierHttpServer`、`session_key`。它们都在 gateway 包内，解决的不是同一件事。

`MessageBus` 解决 Channel 与 `Gateway` 之间的传送。入站和出站各一条队列，结束用 `None`。渠道线程只负责放入已经解析的 `InboundEvent`；占用模型和会话的工作在 Gateway 的线程池。出站也先入队，再由单独线程投递，避免处理线程直接调用渠道发送。`ask` 没有第二条执行路径，只是在出站队列上额外登记等待者。注释里的 Redis 替换没有变成代码里的第二种总线。

`FrontierHttpServer` 解决 frontier 前端的 HTTP 和 SSE，不解决会话串行，也不持有第二份 `AgentLoop`。模块说明写明不引入 fastapi/flask，因为 `ThreadingHTTPServer` 每个连接一个线程，和 Gateway 的线程模型一致，SSE 就是一个阻塞读队列的线程。聊天和重置都调用 `Gateway.ask`。状态、会话列表和调试接口是读已有 Gateway 和 SQLite。访问控制（Origin、Bearer、非本机必须 token）写在这个服务器上，不写在 `Gateway.submit` 上。CLI 不经过这个服务器，它直接 `ask`。

`session_key` 解决「这条入站属于哪一个会话槽」。公式只在 `session_key.py`。Gateway 用它做队列键和 `SessionStore` 的当前行查找。`sessions.session_key` 保存同一字符串。注释写明 DM 与 Group 都带 `user`：`build_memory_scope` 的 DM scope 按 `user_id` 归属，同一槽位只能对应一个 scope，否则 `SessionStore` 拒绝这个槽位。`parse_session_key` 给 cron 把登记时存下的字符串还原成 `SessionSource`，再提交新的 `InboundEvent`。HTTP 调试接口用同一公式定位当前会话。代码和注释里没有另作说明曾经有过第二套键格式。
