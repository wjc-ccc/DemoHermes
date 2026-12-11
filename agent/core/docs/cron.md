# Cron

`agent/core/cron` 负责两件事：把当前用户的定时任务记在该用户目录里，以及到点后用登记时的会话来源向 `Gateway.submit` 送入一条普通 `InboundEvent`。邮件没有单独的轮询线程，只在 `kind=="mail"` 的任务到点时由 `CronScheduler._fire` 调用装配注入的 `fetch_mail(directory)`（即 `agent.core.mail.account.poll_new_mail`）。邮箱账号、IMAP 和 `bind_mailbox` 工具在 `agent/core/mail`，见 [mail.md](mail.md)；cron 包不 import 邮箱代码。

## 1. 这个模块怎么做

### 数据怎么流动

登记发生在已经开始的一轮对话里。模型调用工具名 `schedule`，实现类是 `ScheduleTool`。`execute` 只使用 `ToolInvocationContext.memory_scope` 和 `context.session_key`，不接受调用方指定别的用户目录。`action=add` 在校验通过后构造 `CronJob`，`JobStore.add` 把整份列表写入 `{JobStore.root}/{scope.storage_key}/jobs.json`。`action=list` 和 `action=remove` 只读写这个目录。`ScheduleTool` 不调用 `Gateway.submit`，因此登记、查看、删除本身不再起一轮新的 agent 回合。

`build_runtime` 里 `data_root` 取 `RuntimeConfig.data_root`，缺省为 `agent.core.provider.ROOT / "data"`。`JobStore` 的 `root` 是 `data_root / "users"`。`storage_key` 是 `IdentityScope.storage_key`：对 `identity_payload()` 做 SHA-256。这个 scope 不是 cron 自己算的，来自当前回合上下文。`Gateway._session_for` 用 `build_memory_scope(event.source)` 生成它。该函数只用 `channel`、`chat_id`、`chat_type`、`user_id`，函数体不读 `thread_id`。

到点由 `CronScheduler` 推进。`build_runtime` 把同一个 `JobStore` 同时交给 `ScheduleTool` 和 `CronScheduler`。线程函数 `_run` 每次 `_stop.wait(self._interval)` 之后调用 `tick`。`interval` 默认 `30.0` 秒，`build_runtime` 没有传入别的值。`tick` 调用 `JobStore.due`，扫描 `root` 下所有 `*/jobs.json`，收集 `next_run <= now` 的 `(目录, CronJob)`。对每一条先 `_fire`，然后无论 `_fire` 是否抛错都调用 `JobStore.advance`。

`_fire` 用 `parse_session_key(job.session_key)` 还原 `SessionSource`。还原失败抛 `ValueError`，本条不会 `submit`。`kind=="prompt"` 时 `_submit` 一次：`InboundEvent.text` 为 `job.text`，`channel_prompt` 为 `agent.core.prompt.wake.cron_prompt`，`content` 为空，`metadata` 为空字典。`source` 由原 `SessionSource` 复制，只把 `thread_id` 换成 `cron-{job_id}-{8位hex}`，并把 `reply_to_message_id` 设为 `None`。

`kind=="mail"` 时，`self._fetch_mail(directory)` 返回 `None`（该用户目录没有 `mail.json`，或装配没有注入拉信函数）就记一条警告并返回，不 `submit`。否则 prompt 为 `mail_prompt`，`job.text` 非空时再追加一行「用户对邮件提醒的要求」。拉信游标是该用户目录下的 `mail_state.json`。返回的每封 `Mail` 各 `_submit` 一次：`text` 为 `Mail.render()`，`content` 为附件 `ContentPart` 列表，`metadata` 为 `{"toolset": "notify"}`，`thread_id` 为 `mail-{uid}-{8位hex}`，同样清空 `reply_to_message_id`。没有新邮件时列表为空，不会 `submit`。

`_submit` 只做 `self._gateway.submit(InboundEvent(...))`。`Gateway.submit` 把事件放进 `MessageBus`。`_inbound_dispatch_loop` 取出后用 `build_session_key(event.source, agent_id=self.agent_id)` 得到 key，经 `_schedule` 进入 `_process_inbound`，再进 `_handle`。正文不是 `/help`、`/new`、`/reset` 时，`_handle` 调用 `_run_turn`，`_run_turn` 调用 `AgentLoop.run_turn`。这是 cron 触发 agent 回合的路径。`scheduler.py` 模块注释写明：Gateway 不识别定时任务或邮件，只看到普通 `InboundEvent`。

新 `thread_id` 会变成 `session_key` 末尾的 `thread:{thread_id}`。`SessionStore.get_or_create` 按这个 key 查找 `is_current=1` 的会话，没有就新建。因此每次触发是新的会话槽，不带旧 `messages`。`build_memory_scope` 不看 thread，记忆归属仍是登记时那个用户或群。出站在 `Gateway._outbound_dispatch_loop` 里用 `reply.source.channel` 选择 channel 并调用 `deliver_to_OutboundEvent`。`reply_to_message_id` 已清空，出站不按某条旧平台消息回复。

`parse_session_key` 会校验整条 key 能用 `build_session_key` 还原，但还原出的 `SessionSource` 不含 `agent_id`。重新入站时 Gateway 使用 `AgentLoop.agent_id`（`LoopConfig.agent_id` 默认 `"main"`，与 `build_session_key` 的默认 agent 相同）。登记 key 里的 agent 段只参与校验，不参与新 key 的拼装。

邮件回合的 `channel_prompt` 来自 `wake.mail_prompt`。其中要求不值得提醒时只回复 `wake.silent_reply`，值为 `[NO_NOTIFY]`。`Gateway._outbound_dispatch_loop` 在 `reply.text.strip() == SILENT_REPLY` 时跳过投递。此判断在出站循环，而 `commit_turn` 在 `_run_turn` 里已经执行。所以「不提醒」仍然会跑完一轮并走会话提交，只是不把正文交给 channel。

`kind=="prompt"` 不写 `metadata["toolset"]`。`kind=="mail"` 写入 `notify`。`Gateway._run_turn` 在调用方没传 `assembly_policy` 且 `event.metadata` 含 `toolset` 时，构造 `AssemblyPolicy(toolset=...)` 交给 `run_turn`。`RuntimeConfig.use_action` 与 `main` 的 `--use-action` 默认都为真。为真时 `ActionRuntime.__init__` 执行 `self.toolsets.setdefault("notify", Toolset(name="notify", tools=()))`，旁边注释写「邮件通知轮次使用：不暴露任何工具」。`ToolHandler.freeze` 在有 action 上下文时走 `catalog.specs`，而 `specs` 只遍历 `context.toolset.tools`。`notify` 的 `tools` 为空，这一轮 `ToolSnapshot` 没有工具，交给模型的 schema 为空。`use_action` 为假时，`ToolHandler.begin_turn` 不读 `assembly_policy`，`freeze` 用 `ToolRegistry` 里的全部工具组成 `ToolSnapshot`。限制只留在 `mail_prompt` 的文字里。代码和注释里没有另作说明关闭 action 时如何去掉工具。

附件在 `mail._parse` 里对每个 `iter_attachments()` 调用 `save_media_bytes(..., channel="mail")`。落盘目录是 `agent.core.channel.media.MEDIA_ROOT / "mail"`，即 `ROOT / "data" / "channel" / "media" / "mail"`。这个路径用仓库根下的 `data`，不跟随 `RuntimeConfig.data_root`。空附件或超过 `MediaConfig.max_bytes`（20 MiB）时，`save_media_bytes` 抛 `ValueError`，`_parse` 把失败说明追加进正文，该封邮件仍返回。单封解析的其他异常在 `fetch_new` 里被记下并跳过。

### 内部逻辑和组成部分

`agent/core/cron/__init__.py` 把包写成「定时任务与邮箱唤醒」，并列出四个文件。包的 `__init__.py` 不导出类，装配代码直接导入子模块。

`jobs.py` 定义 `CronJob` 和 `JobStore`。`CronJob` 字段为 `job_id`、`kind`、`text`、`at`、`daily`、`every_minutes`、`session_key`、`next_run`、`created_at`。`job_id` 默认 `uuid.uuid4().hex[:8]`。`kind` 只能是 `"prompt"` 或 `"mail"`，默认 `"prompt"`。`session_key` 没有默认值。模型类不检查三种时间互斥，也不检查 `kind` 与 `text` 的搭配。这些检查在 `ScheduleTool._add`。

时间注释写明按本机本地时间，三选一：

- `at`：一次性。`ScheduleTool._timing` 用 `parse_at`。字符串去掉空白后长度不大于 5 时走 `next_daily`，否则 `datetime.fromisoformat(...).timestamp()`。结果必须大于 `now`，否则 `_timing` 抛 `ValueError`。`advance` 时 `next_run_after` 对既没有 `daily` 也没有 `every_minutes` 的任务返回 `None`，该任务从文件中删除。
- `daily`：字符串，语义是每天的 `HH:MM`。`next_daily` 把本地时间的时分设为该值、秒和微秒归零；若该时刻不晚于 `now`，加一天。
- `every_minutes`：整数。工具参数声明 `minimum: 1`，`_timing` 再拒绝小于 1。`next_run` 为 `now + minutes * 60`。执行后下一次为 `now + every_minutes * 60`，这里的 `now` 是 `tick` 传入的时刻，不是实际 `_fire` 结束时刻。

`next_run_after` 先看 `daily`，再看 `every_minutes`。一条记录若同时带有两者，推进时只按 `daily`。正常的 `ScheduleTool._add` 不允许同时给出。

`JobStore` 持有一把 `threading.Lock`。`jobs.py` 注释写明工具线程登记和调度线程推进共用这把锁。`list`、`add`、`remove` 按一个 `IdentityScope` 定位目录。`add` 调用 `ensure_scope_dir(self.root, scope)` 再建文件。`due` 不按 scope 过滤，对 `root.glob("*/jobs.json")` 排序后逐个读取；单个文件的 `OSError` 或 `ValueError`（含 JSON 解码失败和 `CronJob` 校验失败）只跳过该用户并记日志。`list` / `add` / `remove` 没有这层捕获，当前用户的文件损坏会把异常抛回工具调用。`_save` 先写同目录 `jobs.json.tmp`，再 `Path.replace` 成 `jobs.json`。

`schedule_tool.py` 的 `ScheduleTool` 继承 `agent.core.tools.base.Tool`。`name` 为 `"schedule"`。`action` 只能是 `add`、`list`、`remove`。`list` 的文本里带当前本地时间，工具描述要求模型在需要当前时间时先 `list`。`remove` 找不到 `job_id` 时 `ok=False`。`add` 的拒绝条件是：

- `context.memory_scope is None`
- `parse_session_key(context.session_key)` 得到 `None`
- `source.channel` 属于 `CronConfig.no_push_channels`，即 `frontier` 和 `cli`。错误文案写「请在飞书或微信里登记」。集合里没有 `qq`，也没有把允许的 channel 名字写成白名单。`bind_mailbox` 复用同一个集合
- `kind=="prompt"` 且 `text` 为空
- `kind=="mail"` 时注入的 `is_bound(root / scope.storage_key)` 为假，即当前用户目录没有 `mail.json`。默认 `is_bound` 恒为假，装配时传入 `agent.core.mail.account.is_bound`
- `at`、`daily`、`every_minutes` 给出的个数不是 1
- `_timing` 或 `CronJob` 构造抛出 `ValueError`

群聊的 `build_memory_scope` 返回的 `IdentityScope` 只设置 `tenant_id`（`"{channel}:chat:{chat_id}"`），`user_id` 为 `None`。`bind_mailbox` 拒绝没有 `user_id` 的 scope，群聊目录因此不会有 `mail.json`，群聊里登记邮件任务也会被 `is_bound` 拒绝。

`scheduler.py` 的 `CronScheduler` 保存 `gateway`、`jobs`、`fetch_mail`、`interval`、`clock`。`clock` 默认 `time.time`，`build_runtime` 使用默认。`start` 在 `self._thread is not None` 时直接返回，否则清空停止事件，启动名为 `cron-scheduler` 的 daemon 线程。`stop` 设置事件并 `join(timeout=5)`，然后把 `self._thread` 置为 `None`。`_run` 的循环条件是 `not self._stop.wait(self._interval)`，所以启动后先睡满一个周期才第一次 `tick`。注释写这是为了等各 channel 注册完再投递。`tick` 里 `_fire` 的异常只 `logger.exception`，不阻止随后的 `advance`。因此 session_key 无法还原、IMAP 抛错、用户未绑定邮箱而提前返回，都会推进 `next_run` 或删掉一次性任务。注释只说明 `advance`「推进下一次运行时间；一次性任务删除」，没有另作说明失败后仍推进。`advance` 自己抛错时，这次 `tick` 里排在后面的任务不会继续执行。

IMAP 连接、增量游标规则、`mail.json` 和 `bind_mailbox` 都在 `agent/core/mail`，见 [mail.md](mail.md)。

`JobStore.add` 会调用 `agent.core.memory.memory_scope.ensure_scope_dir` 创建目录。该函数不写 `scope.json`，也不从目录加载身份。

### 什么时候被加载

`build_runtime` 在创建 `ToolRegistry` 并注册计算器、文件、grep、bash、`UseSkillTool` 之后，无条件执行 `JobStore(data_root / "users")`、`tools.register(ScheduleTool(cron_jobs, is_bound=is_bound))` 和 `tools.register(BindMailboxTool(cron_jobs))`。此时 Gateway 尚未构造。Gateway 和 `AgentLoop` 建好之后，`AgentRuntime` 的 `scheduler` 参数固定为 `CronScheduler(gateway, cron_jobs, fetch_mail=poll_new_mail)`。`use_memory`、`use_action` 都不决定这段代码是否执行。没有任何用户绑定邮箱时，调度器照样创建，邮件任务到点只记警告。

`AgentRuntime.start` 的顺序是：已停止则拒绝再次启动；`action` 不为空则先 `action.recover()`；然后 `gateway.start()`；`scheduler` 不为空则 `scheduler.start()`；`memory` 不为空则 `memory.reviewer.start()`。`build_runtime` 总是传入 scheduler，所以正常装配下 `start` 会拉起 `cron-scheduler`。`agent/main.py` 的 `_run_http` 和 `_run_cli` 都是 `build_runtime` 之后立刻 `runtime.start()`，再调用 `autostart_channels(gateway)`。HTTP 模式还会 `start` frontier channel。第一次 `tick` 被推迟一个 `interval`，与「先 start 调度线程、后注册渠道」这个顺序对齐。代码和注释里没有另作说明 30 秒是否总够渠道注册完成。

`AgentRuntime.stop` 先 `scheduler.stop()`，再 `gateway.stop()`。调度线程若正停在 `wait` 上，停止事件会把它唤醒并让循环结束；若正停在 `tick` 里，`join` 最多等 5 秒。线程是 daemon。`runtime.stop` 之外的进程退出不会走这个 `join`。

`ScheduleTool` 进入工具表之后，要等某一轮 `AgentLoop.run_turn` 里模型发起名为 `schedule` 的工具调用，`execute` 才会运行。仓库里构造 `CronScheduler` 和 `JobStore` 的产品代码只有 `agent/core/runtime.py` 的 `build_runtime`。

### 什么时候更新

`jobs.json` 在三处被改写：

- `ScheduleTool._add` 成功时 `JobStore.add` 追加一条并整文件重写
- `ScheduleTool.execute` 的 `action=remove` 找到 `job_id` 时 `JobStore.remove` 整文件重写
- 每个到点任务在 `CronScheduler.tick` 里 `_fire` 返回或抛错之后，`JobStore.advance` 整文件重写：重复任务改 `next_run`，一次性任务从列表去掉

`list` 和 `due` 只读。`due` 与 `advance` 之间会放开锁。`advance` 会重新 `_load`，按 `job_id` 修改仍在文件中的那条；若这段时间任务已被 `remove`，推进时找不到 id，文件里其余任务照原样写回。已经发生的 `_submit` 不会撤掉。

`mail.json` 和 `mail_state.json` 的写入时机见 [mail.md](mail.md)。cron 只把用户目录交给 `fetch_mail`。

调度线程的启停跟着 `AgentRuntime.start` / `stop`。`cron_prompt` 和 `mail_prompt` 在 `scheduler.py` 导入时从 `agent.core.prompt.wake` 绑定。进程内没有重新读取该文件的代码。`poll_new_mail` 每次邮件任务到点都现读该用户的 `mail.json`，绑定或重绑之后不需要重启。

## 2. 什么内容落到数据库

### 落了哪些内容、字段是什么

本模块不读写 SQLite。`agent/core/cron` 下的 Python 没有引用 `SqliteJobStore`、`RuntimeStorage` 或 `sqlite3`。

`agent/core/storage/sqlite/job_store.py` 的 `SqliteJobStore` 读写表 `jobs`。`agent/core/storage/sqlite/schema/001_runtime.sql` 的 `CREATE TABLE jobs` 列是：`id`、`job_type`、`handler_version`、`session_id`、`turn_id`、`dedupe_key`、`input_hash`、`input_json`、`result_json`、`status`、`revision`、`attempt_count`、`lease_owner`、`lease_token`、`lease_expires_at`、`created_at`、`available_at`、`started_at`、`completed_at`、`last_error`。`enqueue_job` 插入的列是 `id`、`job_type`、`handler_version`、`session_id`、`turn_id`、`dedupe_key`、`input_hash`、`input_json`、`status`、`created_at`、`available_at`。`005_memory_cleanup.sql` 更新的 `job_type` 是 `memory.manual_sync`、`memory.manual_maintain`、`memory.extract`。`SqliteMemoryReviewScheduler` 写入和改写的也是 `job_type='memory.extract'`。`002_memory_cycle.sql` 里 `memory_review_turns.batch_job_id` 指向这批记忆作业。schema 目录中没有名为 cron 或 schedule 的表。这些表和列不是 `CronJob` 的存储。

cron 写入的记录在用户目录的 JSON 文件里。字段来自写入函数：

- `JobStore._save` 对每个 `CronJob` 调用 `model_dump(mode="json")` 写入 `jobs.json`。键即模型字段：`job_id`、`kind`、`text`、`at`、`daily`、`every_minutes`、`session_key`、`next_run`、`created_at`。未使用的时间字段会以 JSON `null` 出现，因为 `model_dump` 默认包含取值为 `None` 的字段。
同一目录里的 `mail.json`、`mail_state.json` 由 `agent/core/mail` 写入，字段见 [mail.md](mail.md)。

`JobStore.add` 会调用 `ensure_scope_dir` 创建以 `storage_key` 为名的目录。目录里没有身份文件。cron 不从磁盘还原 `IdentityScope`。

附件字节由 `save_media_bytes` 写成 `data/channel/media/mail/` 下的文件，并作为 `ContentPart` 放进 `InboundEvent.content`。不是数据库行。

`_submit` 之后，`Gateway._run_turn` 会 `SessionStore.get_or_create` 并在回合结束时 `commit_turn`。那会写入 `sessions` 等表。调用栈在 Gateway，cron 包不读这些表，也不写 `jobs`。

### 什么时候落库、为什么落库

没有进入 SQLite 的时机。`RuntimeStorage.open` 仍会在 `build_runtime` 里打开 `data_root / "agent.db"` 并构造 `SqliteJobStore`，那是会话和记忆作业的库。`cron_jobs = JobStore(...)` 与这次打开无关。

`jobs.json` 在登记、删除、到点推进时重写。`jobs.py` 模块注释给出的理由是：按用户存放，路径与记忆、会话共用同一个 scope 的 `storage_key`；工具线程和调度线程共用锁；写入先临时文件再替换。注释没有另作说明为什么不用表 `jobs`。结构上那张表的 `claim` / `lease_token` / `job_type` 由 `MemoryReviewWorker` 领取 `memory.extract` 一类作业，记录里没有 `daily`、`every_minutes`、`session_key` 这些 `CronJob` 字段。

`ensure_scope_dir` 只创建目录。`storage_key` 已是哈希，目录名不是原始用户 id。

### 什么时候被读出来用

`JobStore.list` 在 `ScheduleTool` 的 `action=list` 时读取当前用户的 `jobs.json`，把 `job_id`、`kind`、时间和下次运行时刻写回工具结果，供这一轮模型继续说话。

`_load` 还在 `add`、`remove`、`advance` 改写前，以及 `due` 筛选前执行。`due` 每个 `CronScheduler.tick` 调用一次。到点记录里，`session_key` 交给 `parse_session_key`，`kind` 决定走 prompt 还是邮件，`text` 成为任务说明或邮件偏好，`job_id` 进入新的 `thread_id`。`next_run` 只用于和 `now` 比较。`advance` 再用 `daily`、`every_minutes` 计算下一次；两者都空则删除，`at` 不参与下一次计算。

表 `jobs`、`memory_review_turns` 都不被本模块读取。身份也不从用户目录里的标记文件读取。

## 3. 这个模块为什么出现

### 出现的理由

`__init__.py` 把这三个文件定义为一个包：用户目录里的任务文件、登记工具、到点提交新会话的后台线程。它们共用 `build_runtime` 里那一个 `JobStore`，以及 `data_root/users/{storage_key}/` 这一层目录。`ScheduleTool` 写入的 `CronJob` 就是 `CronScheduler.due` 稍后读出的记录。邮箱没有自己的线程，拉信时刻就是邮件任务自己的 `next_run`。

`runtime.py` 里 `AgentRuntime` 的注释把后台工作写成 memory reviewer、gateway、cron 管理、邮件监督。实现里邮件没有第二条线程。邮件监督就是 `CronScheduler._fire` 在 `kind=="mail"` 时调用注入的 `fetch_mail`。

推送对象钉在登记当时的 `session_key` 上。`schedule_tool.py` 注释写明：模型不能指定别人的目录；frontier 和 cli 不能主动推送；邮件任务只允许已在本用户目录绑定邮箱的用户登记。邮箱属于用户（渠道 + 渠道用户 id），不属于渠道或机器人配置，所以账号放在用户目录而不是 `.env` 或 `registry.json`。

触发时要新开会话，依据在 `scheduler.py` 的模块注释，并与调用链一致：复制 `SessionSource`，替换 `thread_id`，清空 `reply_to_message_id`；新 thread 进入 `build_session_key`，`SessionStore.get_or_create` 因此看不到旧会话；`build_memory_scope` 不读 thread，用户目录不变；出站按 `source.channel` 回到原 channel。唤醒说明放在 `InboundEvent.channel_prompt`，`Gateway._run_turn` 把它作为 `ephemeral_prompt` 传入 `run_turn`。`build_user_message` 的注释写明 `channel_prompt` 不写进消息。用户消息正文是 `job.text` 或 `Mail.render()`。

### 和同类别实现为什么选它

本仓库里会「过一会儿再做事」的入口是 `ScheduleTool` 登记的任务；邮件检查也是其中一种任务。另外两条会循环等待的实现是 `Gateway` 的入站排队，以及记忆侧的 `SqliteMemoryReviewScheduler` / `MemoryReviewWorker`。渠道连接上还有独立循环，例如 `channel_qq.py` 的心跳。用户定时任务使用 `CronScheduler` 这条，是因为只有它读 `jobs.json` 并调用 `Gateway.submit`。

`ScheduleTool` 和 `CronScheduler` 放在同一个包，是因为两者都挂在这一份任务记录上。邮箱拉取不在这里：它属于用户能力，放在 `agent/core/mail`，经装配注入。`ScheduleTool.execute` 只在某轮 `run_turn` 的工具调用里运行，负责 add/list/remove。它没有时钟。`fetch_mail` 的唯一产品调用点是 `CronScheduler._fire`。邮件检查的间隔来自该 `CronJob` 的 `at`、`daily` 或 `every_minutes`，不是 `CronScheduler._interval`。`_interval` 只决定线程多久扫一次所有已到期任务。代码和注释里没有另作说明是否考虑过一条与任务无关的邮件线程。当前结构里不存在第二个 IMAP 循环。

`AgentLoop.run_turn` 执行已经交给它的一轮：参数是 `Session`、用户 `Message`，以及可选的 memory snapshot、`memory_scope`、`ephemeral_prompt`、`assembly_policy`。`AgentLoop` 的构造参数是模型、perception、工具处理、技能、trace 和 `LoopConfig`。类里没有 `JobStore`，没有 `interval`，没有 mailbox，也没有扫描 `jobs.json` 的循环。到点制造 `InboundEvent`、改 `thread_id`、选择 `cron_prompt` 或 `mail_prompt` 这些步骤在 `CronScheduler._submit`。Loop 要等 `Gateway._run_turn` 调用才运行。`agent/core/gateway/gateway.py` 在 `_run_turn` 上方的注释把它标成拉起 agent loop 的接口。把扫描放进 Loop，会让「制造一轮」和「执行这一轮」变成同一个对象的职责。现有拆分把制造留在 cron，把执行留在 Loop。

`Gateway` 自己的线程是 `gw-in-dispatch` 和 `gw-out-dispatch`。`Gateway._schedule` 把已经到达的事件按 `session_key` 串行，不同 key 进线程池。它不读时钟，不打开 `jobs.json`，不登录 IMAP。`submit` 的参数只有 `InboundEvent`。`scheduler.py` 写明 Gateway 不识别定时任务或邮件。第一次扫描推迟一个周期的 `wait` 写在 `CronScheduler._run`，因为 `agent/main.py` 在 `runtime.start()`（其中已经 `scheduler.start()`）之后才 `autostart_channels`。这段等待若改到 `Gateway.start` 里同步扫任务，扫的时候渠道还没注册；现有代码把等待留在 cron 线程。`AgentRuntime.stop` 先停 `CronScheduler` 再停 `Gateway`，使调度线程退出后再关入站队列。代码和注释里没有把这个顺序写成单独的设计说明，顺序写在 `stop` 函数体里。

记忆侧是另一套调度。`RuntimeStorage.__init__` 构造 `SqliteJobStore` 和 `SqliteMemoryReviewScheduler`。`MemoryReviewWorker` 循环里调用 `review_scheduler.flush_due`，再用 `jobs.claim` 领取 `jobs` 表中的作业。`MemoryReviewConfig.poll_interval` 默认 `0.5` 秒。这套线程只在 `config.use_memory` 为真时，由 `memory.reviewer.start()` 启动，处理已经 `commit_turn` 的轮次。它不读 `CronJob`，也不调用 `Gateway.submit`。cron 的文件型 `JobStore` 在 `use_memory` 为假时仍然装配。两边都使用「job」这个词，记录和消费者不同。代码和注释里没有另作说明为什么不把用户定时任务插入表 `jobs`。

QQ 心跳一类渠道循环维持连接，超时后继续发心跳，不调用 `AgentLoop.run_turn`。用户到点要的是一条新的入站事件和随后的一轮对话，这条路径从 `CronScheduler._submit` 进入 `Gateway.submit`。
