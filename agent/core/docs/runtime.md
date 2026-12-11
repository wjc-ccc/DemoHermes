# Runtime

`agent/core/runtime.py` 的 `build_runtime` 把存储、技能、工具、可选的 Memory 与 Action、Perception、`AgentLoop`、`Gateway`、定时器和环境快照收成一个 `AgentRuntime`。`AgentRuntime.start` / `stop` 只负责这些后台对象的启停。渠道线程不在 `start` 里拉起，由 `agent/main.py` 在 `runtime.start()` 之后启动。

`agent/core/provider.py` 在这里只提供四个符号：`ROOT`、`build_admission_policy`、`build_context_judge`，以及 `on_turn_committed` 里的 `SYSTEM_PROMPT_PATH`。模型对象来自 `ModelRegistry.default()` 或调用方传入的 `model_registry`。

## 1. 这个模块怎么做

### 数据怎么流动

配置先进 `build_runtime`，出来的是已经接好线的 `AgentRuntime`。进程入口不把依赖散落在 `Gateway` 或 `AgentLoop` 里面。

`agent/main.py` 的 `main` 先 `setup_logging()`，再解析参数。默认走 `_run_http`；`--cli` 走 `_run_cli`。两边都先 `build_runtime(RuntimeConfig(use_memory=..., use_action=...))`，再 `runtime.start()`。`RuntimeConfig` 的默认值是 `use_memory=True`、`use_action=True`、`workers=2`。命令行 `--use-memory` 默认开，`--use-action` 默认开。`--enable-memory-debug` 只传给 HTTP 服务，不进入 `build_runtime`。

一条用户消息的路径是：渠道把载荷变成 `InboundEvent`，`Gateway.ask` 或 `submit` 进入 `Gateway`，`Gateway._run_turn` 调用已注入的 `AgentLoop`，成功后 `SqliteSessionStore.commit_turn`。`commit_turn` 成功，`Gateway._run_turn` 才调用 `gateway.on_turn_committed`。这个属性在装配末尾被设成 `AgentRuntime.on_turn_committed`。`use_memory` 为真时，该钩子先 `memory.reviewer.notify(turn)`，再 `environment.capture(...)`。`use_memory` 为假时函数直接返回，不写快照。

`/new` 与 `/reset` 在 `Gateway._handle` 里走 `store.close_and_reset`。事务成功后调用 `gateway.on_session_end`，装配时把它设成 `AgentRuntime.on_session_end`。有 Memory 时只 `memory.reviewer.notify(session)`，不拍环境快照。

停机从 `runtime.stop()` 往回拆：先停定时器，再停 `Gateway`（连带已注册渠道），有 Memory 时把未成批的审查轮次收成作业并停 reviewer，然后停 Bash 后台进程和工具线程池。

### 内部逻辑和组成部分

`build_runtime` 的构造顺序如下。每一步只列出交给下一层的依赖。

1. 解析 `RuntimeConfig`。没传 `memory_context_config` 时，用环境变量 `AGENT_MEMORY_MANUAL_TOKENS`、`AGENT_MEMORY_EXPERIENCE_TOKENS` 写成一份 `MemoryContextConfig`；传了就用那一份，不再读这两个环境变量。`data_root` 缺省为 `provider.ROOT / "data"`。
2. `models`：参数 `model_registry` 不为空就用它，否则 `ModelRegistry.default()`。随后 `models.get()` 取出默认模型，传给 Perception 和 `AgentLoop`。
3. `EventBus()` 与 `PerceptionTrace()` 各一个。`AgentLoopTrace(events, perception_trace)` 作为 `trace`，后面同时交给 `AgentLoop`；`use_action` 为真时也交给 `build_action_runtime`。
4. 存储。`use_action` 为真时才 `from agent.core.action.storage.migrations import schema_directory`，`extra_schema_dirs=(schema_directory(),)`；为假时该元组为空，不导入 Action。然后 `RuntimeStorage.open(data_root / "agent.db", extractor_version=MemoryExtractor.version, extra_schema_dirs=schema_dirs, memory_schedule_config=schedule, experience_config=config.memory_experience_config)`。`schedule` 来自 `config.memory_schedule_config` 或新建的 `MemoryScheduleConfig()`。注释写明：会话事实始终落库，Memory 开关只控制记忆能力的装配与生命周期。
5. 技能。`data_root / "skills"` 建目录后 `SkillRegistry(skill_dirs=[skills_root])`。紧接着 `SkillRepository(skills_root, db=storage.db).record(skills.loaded())`。同段注释写明：目录注册是启动事实，版本库只备份，不参与启动。
6. 工具。新建 `ToolRegistry()`，按这个顺序 `register`：`CalculatorTool`、`ReadFileTool`、`WriteFileTool`、`EditFileTool`、`GlobTool`、`GrepTool`、`BashTool`、`UseSkillTool(skills)`。`JobStore(data_root / "users")` 交给 `ScheduleTool(cron_jobs, is_bound=mail.account.is_bound)` 和 `BindMailboxTool(cron_jobs)`，两者再注册进同一个 `ToolRegistry`。
7. Memory。`use_memory` 为假时 `memory` 保持 `None`。为真时 `MemoryBuilder(storage, models, root=data_root / "memory", project_root=ROOT, config=config).build()`，并把 `memory.tools` 逐个 `tools.register`。`build` 的结果供后面使用的是 `memory.context`、`memory.tools`、`memory.reviewer`（运行时对象是 `MemoryReviewWorker`）。
8. Action。`use_action` 为假时 `action` 保持 `None`。为真时 `build_action_runtime(storage, tools, config=config.action_config, event_bus=events, skill_repository=skills, trace=trace)`。这里的 `skill_repository` 参数收到的是上面的 `SkillRegistry`。注释写明可选模块在装配处注入，关闭时不导入 Action；只开 Action 时不注册 Memory 工具，也不启动后台提炼。
9. 工具执行口。`action` 不为空时，`handler, dispatch = action.handler, action.dispatch`。否则 `dispatch = ToolDispatch(trace, registry=tools)`，`handler = ToolHandler(dispatch, registry=tools)`。这两份对象既进入 `AgentLoop`，也放进 `AgentRuntime`，停止时停的是这一份 `dispatch`。
10. Perception。直接使用 `config.perception_config` 或默认 `PerceptionConfig()`。准入策略保留 readback 能力设置；Anchor 与准入判官由运行时注入。没有本地 token 预算装配。
11. `AgentLoop`。`AgentLoop(model, perception=perception, tool_handler=handler, skills=skills, trace=trace, config=config.loop_config or LoopConfig(), memory_usage=...)`。`memory_usage` 仅在 `memory` 不为空，且经验配置为空或 `enabled` 为真时传入 `storage.card_decisions`，否则为 `None`。上方注释把 Loop 标成感知、工具和 skill 的使用方。
12. `Gateway`。`Gateway(loop=loop, store=storage.sessions, memory_context=memory.context if memory else None, workers=config.workers, event_bus=events, action_runtime=action, perception_trace=perception_trace)`。构造时不传入 `on_turn_committed`。上方注释把 Gateway 标成 Loop 的调用方，并负责渠道校验、消息总线和 store。
13. 定时器。`CronScheduler(gateway, cron_jobs, fetch_mail=mail.account.poll_new_mail)`。拉信函数按任务所在用户目录读取 `mail.json`，未绑定返回 `None`，见 [mail.md](mail.md)。`interval` 用类默认值 30 秒。
14. `AgentRuntime`。收进 `config`、`gateway`、`loop`、`models`、`tools`、`skills`、`storage`、`memory`、`action`、`events`、`perception_trace`、`tool_handler`、`tool_dispatch`。`environment` 为 `EnvironmentSnapshotter(storage.executions)` 当且仅当 `use_memory` 为真，否则 `None`。`scheduler` 为上一步的 `CronScheduler`。
15. 回绑与渠道注册。`bind_mailbox.publish = gateway.bus.publish_outbound`，`gateway.describe_agent = runtime.describe`，`gateway.on_turn_committed = runtime.on_turn_committed`，`gateway.on_session_end = runtime.on_session_end`，然后 `gateway.register_channel(FrontierChannel())`。`FrontierChannel` 无构造参数。

`AgentRuntime.start` 的顺序：

1. `_started` 已为真则返回。`_stopped` 已为真则抛 `RuntimeError("已停止的 Runtime 不能重新启动")`。
2. `action` 不为空则 `action.recover()`。注释 ACTION-HOOK-09：先查证遗留动作，再接收请求；模块关闭时没有这一步。
3. `gateway.start()`。拉起 Gateway 的入站、出站线程。
4. `scheduler` 不为空则 `scheduler.start()`。`build_runtime` 总会传入调度器。`agent/core/cron/scheduler.py` 的 `CronScheduler._run` 先等待一个周期再 `tick`，那里的注释写首次扫描推迟，等渠道注册完再投递。
5. `memory` 不为空则 `memory.reviewer.start()`。
6. `_started = True`。

`start` 方法体内、`action.recover()` 之前有注释「启动 channel 启动」。方法体没有调用任何 `channel.start()`。渠道启动在 `main` 里，位于 `runtime.start()` 之后。

`agent/main.py` 在 `runtime.start()` 之后的顺序：

- HTTP（`_run_http`）：`autostart_channels(gateway)` 按 `agent/core/channel/registry.py` 的 `PLATFORM_CHANNELS`（飞书、QQ、微信）在凭据齐全时 `register_channel` 并 `start`。然后 `gateway.get_channel("frontier").start()`。再构造 `FrontierHttpServer(gateway, port=port, enable_memory_debug=..., observe_databases={"agent": runtime.storage.db.path}, api_token=AGENT_HTTP_TOKEN, allowed_origins=AGENT_HTTP_ALLOWED_ORIGINS)` 并 `serve_forever()`。`KeyboardInterrupt` 后 `server.server_close()`，然后 `runtime.stop()`。
- CLI（`_run_cli`）：在 `runtime.start()` 之前额外 `gateway.register_channel(CliChannel())`。`start` 之后同样 `autostart_channels(gateway)`，再 `cli.start()`。对话循环调用 `gateway.ask`。退出时 `runtime.stop()`。

`AgentRuntime.stop` 的顺序：

1. `_stopped` 已为真则返回。
2. `scheduler` 不为空则 `scheduler.stop()`。
3. `gateway.stop()`。`Gateway.stop` 对已注册渠道逐个 `channel.stop()`，再关 `MessageBus`、入站出站线程和线程池。Frontier、CLI 和自动启动的平台渠道都在这里停，前提是它们已经 `register_channel`。
4. `memory` 不为空时：`storage.review_scheduler.flush_all()`，然后 `memory.reviewer.stop(timeout=30)`，再 `memory.reviewer.process_pending()`。
5. `stop_background()`（`agent/core/tools/local_support.py`），结束 Bash 工具留下的后台进程。
6. `tool_dispatch.stop()`。`use_action` 为真时这份 `tool_dispatch` 就是 `action.dispatch`。`stop` 不调用 `action.stop()`。
7. `_started = False`，`_stopped = True`。

`describe` 只读内存里的注册表，返回 `RuntimeDescription`（是否装配了 memory / action、存储名 `sqlite`、数据库路径、`loop.model.name`、工具名、技能名）。它不写库。

### 什么时候被加载

导入 `agent.core.runtime` 不打开数据库，也不起线程。装配发生在 `build_runtime` 被调用时。

默认进程只有 `agent/main.py`：`main` → `_run_http` 或 `_run_cli` → `build_runtime` → `runtime.start()` → 渠道 `start` → 服务循环或终端循环 → `runtime.stop()`。没有独立的 `cli.py`，终端模式是 `python main.py --cli` 进入 `_run_cli`。

`scripts/probe_real_agent.py` 和若干测试也会调用 `build_runtime` 再 `start` / `stop`。那是脚本和测试入口，不改变 `main` 的启动顺序。

### 什么时候更新

一次 `build_runtime` 把对象图定死。`start` 成功后再调用 `start` 直接返回。`stop` 之后再 `start` 会抛「已停止的 Runtime 不能重新启动」。换 `data_root`、Memory 或 Action 开关，要新进程里重新 `build_runtime`。`SkillRegistry` 只在构造时扫描 `data_root / "skills"`，Runtime 之后不再扫目录。

运行中的库更新有两处，都不是重装配：

- `use_memory` 为真时，每一轮 `commit_turn` 成功后 `on_turn_committed` 更新该轮 `turns.environment_json`。
- `stop` 且 `memory` 不为空时，`flush_all` 把尚未分配批次的审查轮次收成作业。

`on_session_end` 只通知 reviewer，不改环境快照。

## 2. 什么内容落到数据库

`runtime.py` 和 `environment_snapshot.py` 都没有 SQL。写库发生在它们调用的存储函数里。

### 落了哪些内容、字段是什么

打开库与迁移，发生在 `RuntimeStorage.open`：

- `agent/core/storage/sqlite/database.py` 的 `connect` 创建 `data_root / "agent.db"` 的父目录并连接。`migrate`（`agent/core/storage/sqlite/migrations.py`）按文件名排序执行 `agent/core/storage/sqlite/schema/*.sql`。`use_action` 为真时额外执行 `schema_directory()` 下的 Action SQL。每份迁移写入 `schema_migrations` 的 `version`、`checksum`、`applied_at`。
- `turns.environment_json` 由 `001_runtime.sql` 建出：`TEXT`，允许空，非空则 `json_valid`。`010_storage_contract.sql` 把同表的 `payload_json`、`completed_at`、`error_code` 改名为 `turn_json`、`finished_at`、`error_text`，不改 `environment_json`。当前 `insert_turn` 插入的列是 `turn_id`、`session_id`、`sequence_no`、`status`、`started_at`、`finished_at`、`error_text`、`turn_json`、`created_at`、`input_token_count`、`output_token_count`。这一步不写 `environment_json`，列保持空。
- `RuntimeStorage.__init__` 里 `SqliteMemoryReviewScheduler.bootstrap` 会 `UPDATE jobs`（`job_type='memory.extract'` 的 `handler_version`），并对尚未记账的已完成轮次 `INSERT memory_review_turns`。`open` 在 Memory 开关判断之前执行，所以 `use_memory` 为假也会跑 `bootstrap`。

技能备份，发生在 `SkillRepository.record` → `_append_if_changed`。内容哈希与 `skill_versions` 最新一版不同时 `INSERT`：`name`、`source`、`revision`、`description`、`body`、`content_hash`、`created_at`。哈希相同则不插入。`014_skill_versions.sql` 写明启动不读这张表。

环境快照是本模块在轮次提交之后写入的内容。`EnvironmentSnapshotter.capture` 组一个 `EnvironmentSnapshot`，`SqliteExecutionStore.put_environment` 执行 `UPDATE turns SET environment_json=? WHERE turn_id=?`。JSON 是 `snapshot.model_dump_json()`，字段为：

| JSON 字段 | `AgentRuntime.on_turn_committed` 这条调用实际写入的值 |
| --- | --- |
| `snapshot_id` | `uuid.uuid4().hex[:12]` |
| `session_id` | `turn.session_id` |
| `turn_id` | `turn.turn_id` |
| `captured_at` | `time.time()`，秒，浮点，放在 JSON 里，不是 SQL 时间列 |
| `cwd` | 调用当时的 `os.getcwd()` |
| `git` | 调用未传 `git`，序列化结果是 `{}` |
| `runtime.model_name` | 调用固定传 `model_name=None`，JSON 为 `null` |
| `runtime.prompt_hash` | 实际生效的 `PromptConfig.system_prompt` 正文的 SHA-256 |
| `runtime.tool_schema_hash` | `tools.get_schemas()` 的规范 JSON（`sort_keys=True`）的 SHA-256 |
| `runtime.skill_versions` | `{技能名: Skill.content_hash}`，来自当时的 `SkillRegistry.list_skills` / `get`，不是 `skill_versions` 表 |
| `schema_version` | 模型默认值 `1` |

`environment_snapshot.py` 的模块说明写捕获 cwd、git 和 runtime（model、prompt hash、tool schema、skill 版本）。当前这条生产调用留下的 `git` 是空对象，`runtime.model_name` 是 `null`。类的 `capture` 仍接受调用方传入的 `git` 字典和 `model_name`。

`put_environment` 要求 `turns` 里已有该 `turn_id`，且行上的 `session_id` 与快照一致，否则 `IntegrityError`。该行已有 `environment_json` 且与新 payload 不同时抛 `AuditConflictError`。payload 相同则再次 `UPDATE`。

停止且 `memory` 不为空时，`SqliteMemoryReviewScheduler.flush_all` 读 `memory_review_turns` 里 `batch_job_id IS NULL` 的 scope，经 `flush_scope` 写入 `jobs`（`job_type='memory.extract'`，`trigger_type` 为 `shutdown`），并 `UPDATE memory_review_turns.batch_job_id`。

轮次行、消息行、工具行由 `Gateway._run_turn` → `SqliteSessionStore.commit_turn` → `insert_turn` / `insert_session_facts` 写入。那不是 `AgentRuntime` 的 SQL。快照更新依赖这次插入已经成功。

### 什么时候落库、为什么落库

`RuntimeStorage.open` 在 `build_runtime` 前半段执行，早于技能、工具、Loop 和 Gateway。原因是后面的 `SkillRepository`、`Gateway.store`、Memory、Action 和快照器都要这份已经迁移过的库。`agent/core/storage/sqlite/runtime_storage.py` 把 `open` 标成应用里初始化 SQLite 的入口。

`SkillRepository.record` 紧跟 `SkillRegistry` 扫描。`runtime.py` 该段注释写版本库只做备份。写入失败只记日志，不中断装配（`record` 自己吞掉异常）。

环境快照在 `Gateway._run_turn` 的 `commit_turn` 成功之后。`Gateway` 注释写明提交失败不唤醒钩子。`on_turn_committed` 在 `memory is None` 时返回，因此关闭 Memory 的进程不写 `environment_json`；`build_runtime` 也只在 `use_memory` 为真时构造 `EnvironmentSnapshotter`。`environment_snapshot.py` 说明快照用于运行观测和评测环境对照，并写明不宣称能精确复现完整 LLM payload。钩子里的 `notify` 和 `capture` 各自有 `try/except`，失败只打 `env snapshot 失败` 或 reviewer 日志。`Gateway._run_turn` 对钩子还有一层 `try/except`，快照失败不改已经提交的回复。

`flush_all` 只在 `AgentRuntime.stop` 且装配了 Memory 时调用，把停机前还没成批的审查轮次收成 `memory.extract` 作业。

### 什么时候被读出来用

对话主路径不读这份快照。`AgentLoop` 和 `Gateway._run_turn` 都不会调用 `EnvironmentSnapshotter.get`。`agent/` 生产代码里没有 `get` 的调用方。测试 `tests/core/test_env_snapshot_audit.py` 会调用它。`get` 转到 `SqliteExecutionStore.get_environment`：按 `json_extract(environment_json, '$.snapshot_id')` 读回 JSON，再 `EnvironmentSnapshot.model_validate`。

`SqliteExecutionStore.get_turn` 的返回值带 `environment` 键，内容是该行 `environment_json` 解析后的对象，空则 `None`。`list_turns` 不选这列。HTTP 在 `enable_memory_debug` 开启时，`agent/core/gateway/http_api.py` 的 `_Handler._handle_debug_turn`（`GET /api/debug/memory/turn`）把 `get_turn` 的整份字典返回，因此包含 `environment`。`_handle_debug_trace` 也调用 `get_turn`，只用其中的 `perception_trace`。`GET /api/debug/tables/rows` 经 `read_table_page` 对表 `SELECT *`，分页读 `turns` 时单元格里会有 `environment_json` 原文。`main` 的 HTTP 模式把 `runtime.storage.db.path` 放进 `observe_databases`。CLI 模式不启动 `FrontierHttpServer`，没有这两条 HTTP 读路径。

`catalog_metadata.py` 把列说明写成「本轮环境快照」，供 `list_catalog` 展示字段含义。下一轮推理不使用这份 JSON。

`skill_versions` 在启动装配时不被读取。`014_skill_versions.sql` 与 `SkillRegistry.freeze` 都标明技能冻结不读版本库。

## 3. 这个模块为什么出现

### 出现的理由

文件头写的职责是应用装配与生命周期：模型、渠道、网关、技能、工具和存储都在 core 内装配。类注释写它负责后台进程或线程的启动，点名 memory reviewer、gateway、cron 和邮件监督。

这些对象的生命周期互相卡顺序，不能在某个子模块第一次被用到时现造：

- 库必须先于技能备份、会话存储、Memory、Action 和快照器存在。`RuntimeStorage.open` 放在 `build_runtime` 前段。
- Memory、Action 是开关。注释写会话始终落库；ACTION-HOOK-08 写可选模块在装配处注入，关闭 Action 时不导入 Action。`use_memory` 同时决定是否 `MemoryBuilder.build`、是否把 `memory.context` 交给 Gateway、是否构造 `EnvironmentSnapshotter`、以及 `start` / `stop` 是否碰 reviewer。
- `ScheduleTool` 要先拿到 `JobStore`，`CronScheduler` 又要拿到已经构造好的 `Gateway`。调度器因此排在 Gateway 之后、`AgentRuntime` 之前。
- `start` 必须先 `action.recover()` 再 `gateway.start()`，注释 ACTION-HOOK-09 把原因写成先查证遗留动作再接收请求。`stop` 则先停调度器和 Gateway，再 `flush_all` 并停 reviewer，最后停后台命令和工具线程池。
- 轮次钩子要同时看见 Gateway、Memory、工具注册表和技能注册表。所以三个回调在 `AgentRuntime` 造完之后才赋给 Gateway：`describe_agent`、`on_turn_committed`、`on_session_end`。

### 和同类别实现为什么选它

组装根是 `build_runtime` 加上 `AgentRuntime`。`Gateway` 和 `AgentLoop` 在这份文件里只作为被构造、被注入的对象出现。

`build_runtime` 先造存储、技能、工具、可选 Memory、可选 Action、Perception，再把结果传进 `AgentLoop(...)`。传给 Loop 的是 `model`、`perception`、`tool_handler`、`skills`、`trace`、`config`、`memory_usage`。Loop 的构造调用拿不到 `RuntimeStorage`、`Gateway`、`CronScheduler`、`EnvironmentSnapshotter`。文件里 Loop 上方的注释把它限制在感知、工具和 skill。

`Gateway(...)` 排在 Loop 之后。传入的是 `loop`、`storage.sessions`、可选的 `memory.context`、`workers`、`event_bus`、`action_runtime`、`perception_trace`。Gateway 的构造调用不创建 `ModelRegistry`、`SkillRegistry`、`ToolRegistry`、`JobStore` 或快照器。下一行注释把渠道、消息总线和 store 字段读取放在 Gateway 一侧，也就是 Loop 已经装配完成之后。

`CronScheduler` 的第一个参数就是这个 Gateway。把它放进 `Gateway.__init__` 里会让 Gateway 再拥有 `JobStore` 和邮箱；放进 `AgentLoop` 则与「Loop 不持有渠道和总线」的装配方式相反。`build_runtime` 在两者都存在之后再 `CronScheduler(gateway, cron_jobs, mailbox=...)`。

Action 的导入包在 `if config.use_action` 里。这个分支若挪进 `Gateway` 或 `AgentLoop` 的构造函数，关闭 Action 时那一层仍然会碰到导入，和 ACTION-HOOK-08 的写法规冲突。`action.recover()` 放在 `AgentRuntime.start` 的 `gateway.start()` 之前，启停顺序因此只有一处。

钩子同样要求组装根在两边之外。`on_turn_committed` 使用 `self.memory`、`self.environment`、`self.tools`、`self.skills`。这些字段在 `AgentRuntime.__init__` 里汇总。`build_runtime` 末尾把该方法赋给 `gateway.on_turn_committed`，而不是在 `Gateway(...)` 的参数里新建一套记忆和快照。
