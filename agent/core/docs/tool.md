# Tool

本模块是进程内的具名操作表。模型只收到 OpenAI function schema；真正的 `execute` 由 `ToolHandler` 交给 `ToolDispatch`，再按名字找到 `ToolRegistry` 里的实例。`agent/core/tools/` 是工具实现，`agent/core/tool_handler.py` 的 `ToolHandler` 和 `agent/core/tool_dispatch.py` 的 `ToolDispatch` 是派发层，三者一起构成模块。

## 1. 这个模块怎么做

### 数据怎么流动

一次工具往返的数据是：schema 出去，名称和参数回来，`ToolCallResult` 变成 `ToolCall`，再变成一条 `role="tool"` 消息回到下一轮模型请求。

`AgentLoop.run_turn`（`agent/core/agent_loop.py`）在进入迭代前调用 `tool_handler.begin_turn`。参数是 `TurnContext`：`session_id`、`session_key`、`turn_id`、当前用户消息的 `source_message_id`、`author_id`、`channel`、`memory_scope`、`assembly_policy`、`agent_id`。返回的 `ToolTurnContext` 带着 `ToolInvocationContext`。随后 `_freeze_skills` 只调用一次 `SkillRegistry.freeze`，再用 `ToolTurnContext.with_skills` 把 `SkillSnapshot` 放进调用上下文。接着 `tool_handler.freeze(tool_context)` 得到本 turn 的 `ToolSnapshot`。技能正文和工具 schema 的冻结在这里结束；后面的迭代不再重新冻结。

每一轮迭代做两件事。工具 schema 已在进循环前冻结，迭代里不再取。

1. `perception.build(..., snapshots=(memory_snapshot, skill_snapshot, tool_snapshot))`。`ToolSnapshot.render()` 产出 kind 为 `tool_schemas` 的块，Perception 用它估价，并把同一份 schema 放进 `PerceptionResult.tool_schemas`。Action 关闭时，`ToolHandler.freeze` 用注册表里每个工具的 `name`、`description`、`parameters` 组成 `ToolSpec`，`render()` 包成 OpenAI function schema，内容和 `Tool.to_openai_schema()` 相同。Action 开启时，`freeze` 走 `ActionToolCatalog.specs`，只含当前 `ToolContext.toolset.tools`，描述末尾追加该工具 `action_policy` 的 `when_to_use` / `when_not_to_use`。空注册表得到空的 `ToolSnapshot`，`tool_schemas` 为 `()`。
2. 循环把 `list(perception_result.tool_schemas)` 传给 `_chat_with_retry(..., tool_schemas=schemas)`。`_chat_with_retry` 把空列表收成 `None`，调用 `model.chat(messages, tools=tools or None)`。`agent/core/model/baseStructure.py` 的 `BaseModel.chat` 把 `tools` 标成 `list[dict] | None`。模型返回 `ModelResponse`。`finish_reason == "length"` 时，未完成的工具批次不执行，助手消息以 `status="failed"` 留在会话里，本 turn 以 `model_output_truncated` 结束。`response.has_tool_calls` 为真时才执行。缺少 `id` 的请求补 `uuid`。`build_assistant_message` 先把助手消息写入 `session`。工具结果不分配本地 token 预算，调用 `self.tool_handler.handle_batch(response.tool_calls, tool_context)`。

`handle_batch` 的返回值是 `ToolCall`。循环对每条记录：把 `tool_call_id` 记入发出这次调用的助手消息 `tool_call_ids`，追加到 `session.tool_calls`，若 `ok` 且 `readback_reference` 有值则调用 `AgentLoop._pin_readback`，根据本回合实际投影集合钉住定案，并立即记录误判质量计数，再 `session.add_message(build_tool_message(record))`，然后 `continue` 进入下一轮迭代。`build_tool_message`（`agent/core/building_messages.py`）用 `result_json.text` 作 `content_text`；失败时文本是 `工具执行失败: {error_text}`。`metadata["tool_call_id"]` 取 `provider_tool_call_id`，与助手消息里的协议调用 id 对应。没有工具调用时，助手纯文本成为本 turn 的 `TurnResult.final_text`，循环停止。迭代超过 `tool_context.max_iterations` 或 `LoopConfig.max_iterations` 时写入固定的超限说明，`error="max_iterations"`，不再执行工具。

`ToolHandler._handle_one` 为每次请求生成 `fact_id`，调用 `trace.tool_start`，组装 `ToolDispatchItem`（`request`、`invocation`、`effective_args`、`fact_id`、`started_at`）。Action 关闭时 `context.action` 为空，`ToolDispatch.dispatch` 走 `_dispatch_basic`：`registry.get(name)` 后 `tool.execute(effective_args, context=invocation)`。名字不存在时返回 `工具不存在`，并带上 `list_tools()`。`arguments_raw` 能解析且与 `arguments` 不一致时返回 `invalid_argument_syntax`，不调用 `execute`。`execute` 抛出的异常被收成 `ok=False` 的 `工具执行异常`。`dispatch` 若成功且 `output.text` 为空、其余键还有值，用 `render_tool_result` 补上 `text`。最后组装 `ToolCall`：`tool_call_id=fact_id`，`turn_id` 为本次调用的轮次，`status` 为 `success` 或 `error`，整份 `output` 写入 `result_json`，并带上 `arguments_json`、`error_text`、`pending_mutation`、`readback_reference`、耗时。`trace.tool_result` 在返回前发出。

Action 开启时，`build_runtime` 使用 `ActionRuntime.handler` / `ActionRuntime.dispatch`，这两个对象不持有 `ToolRegistry`。执行对象是装配时放进 `BuiltinToolAdapter` 的那个 `Tool` 实例。`handle_batch` 按 `policy_for(...).effect == "read"` 把读请求攒批，用 `ThreadPoolExecutor`（`config.max_read_workers`）并行；非读请求先排空读队列，再逐个执行。`_prepare` 在 `execute` 之前调用 action 的 `ledger.begin_attempt`、`PreGuard.check`、`ledger.reserve` / `ledger.block`。被拒绝的票 `mode="return"`，直接带回 `ok=False`。`ledger.reserve` 发现调用方不是占用者时：已成功的条目 `mode="replay"`，经 `revalidate_publication` 回放，不再执行；本 turn 里 phase 已是 `prepared` 的暂存修改也 `mode="return"`，文本为「修改已暂存，等待本轮提交。」真正执行走 `_dispatch_action`：线程池调用 `BuiltinToolAdapter.invoke`，超时为 `policy.timeout_s`。`invoke` 再调用 `tool.execute`；预算存在时先减去 32 再传入。返回后 `settle` 调用 `ledger.update` 和 `PostGuard.check`。读效果超时记 `failed` 并 `release`；非读超时记 `unknown`，租约不因超时释放。`deferred_commit` 且 `ok` 的结果把账本 phase 写成 `prepared`，`effect_state` 写成 `started`，不释放租约。`ToolCall` 额外带上 `action_evidence` 和 `action_trace`。账本表的字段属于 action，这里只保留这条派发边界。

### 内部逻辑和组成部分

`agent/core/tools/base.py` 的 `Tool` 是抽象基类。类属性是 `name`、`description`、`parameters`、`action_policy`、`action_operations`。`execute(arguments, *, context) -> ToolCallResult` 由子类实现。`to_openai_schema` 固定产出 `{"type": "function", "function": {name, description, parameters}}`。`action_policy` 未声明的工具，在 `build_action_runtime` 里直接 `ValueError`，不能进入受控路径。

`agent/core/tools/registry.py` 的 `ToolRegistry` 用 `dict[str, Tool]` 保存实例。`register` 以 `tool.name` 为键，同名后来者覆盖先来者。`get` / `list_tools` / `get_schemas` 是全部公开操作。文件末尾「分发执行」注释下没有实现；执行不在注册表里。

`agent/types/tools.py` 的 `ToolCallResult` 字段是 `ok`、`output`、`error`、`pending_mutation`、`readback_reference`。`output` 里 `text` 回注模型，其余键给程序读取。`ToolInvocationContext` 字段是 `session_id`、`turn_id`、`session_key`、`source_message_id`、`memory_scope`、`skills`。

`agent/core/tools/local_support.py` 不是工具。它保存本进程、按 `session_id` 分开的状态：`_full_reads`（本会话已完整读过的绝对路径）、`_cwd`（会话工作目录，缺省 `Path.cwd()`）、`_background`（后台 `Popen`）。锁是模块级 `_lock`。这些字典不写 action 账本，也不做目录囚禁。`AgentRuntime.stop` 调用 `stop_background`：Windows 用 `taskkill /F /T /PID`，其他系统 `kill`，然后清空字典。临时日志文件不在这里删除。

内置工具与参数如下。除记忆工具外，它们都不调用 SQLite。

`calculator`（`CalculatorTool`，`calculator_tools.py`）：参数 `expression`。`ast.parse(..., mode="eval")` 后 `_safe_eval` 只允许数字、`+ - * / // % **`、正负号、括号和 `abs` / `round` / `min` / `max` / `sqrt`。整数结果去掉 `.0`。`context` 不参与计算。不写磁盘。

`read_file`（`ReadFileTool`）：参数 `file_path`（绝对路径）、可选 `offset`（从 1 起）、`limit`（默认 `READ_PAGE_LINES=2000`）。拒绝目录、图片后缀、`.pdf`、非 UTF-8 和含 NUL 的文件。空文件、从第 1 行读完全部行、以及 `.ipynb`（解析 cells 后整份返回）会 `mark_full_read`。部分视图的 `output.text` 标明 `PARTIAL view`，且 `output.full_read` 为假，不调用 `mark_full_read`。不写目标文件。

`write_file`（`WriteFileTool`）：参数 `file_path`、`content`。已存在的文件必须 `has_full_read` 为真，否则拒绝。`_atomic_write` 把 UTF-8 字节写到同目录 `原名.agent-tmp`，再 `os.replace` 到目标绝对路径；父目录不存在则创建。成功后 `mark_full_read`。不追加。

`edit_file`（`EditFileTool`）：参数 `file_path`、`old_string`、`new_string`、可选 `replace_all`。文件必须已存在且本会话完整读过。`old_string` 按字面量计数，默认必须恰好一次。替换前把 `\r\n` 折成 `\n`，写回时若原文含 `\r\n` 再折回去，经同一个 `_atomic_write` 落地。成功后不重新 `mark_full_read`，原标记仍在。

`glob`（`GlobTool`）：参数 `pattern`（相对模式，支持 `**` 和一层花括号）、可选 `path`（绝对目录）。`path` 省略时用 `cwd_for(session_id)`。`Path.glob` 收集文件，按 `st_mtime` 从新到旧，最多 `GLOB_LIMIT=100`。不套 `.gitignore`。不写文件。

`grep`（`GrepTool`）：参数 `pattern`（正则）、可选 `path`、`glob`、`type`、`output_mode`（`files_with_matches` / `content` / `count`，默认第一种）、`multiline`、`head_limit`、`offset`。`path` 省略时从会话工作目录开始。`shutil.which("rg")` 有结果时执行 `rg --json --no-config --no-require-git`，子进程超时 110 秒；rg 报无法识别的参数，或本机没有 rg 时，走 `_search_python`。Python 路径用 `iter_search_files`，跳过 `.git` 并应用沿途 `.gitignore`；显式文件路径不走这次忽略规则。只读文件和 rg 的标准输出，不写结果文件，不写 SQLite。

`bash`（`BashTool`）：参数 `command`，可选 `timeout`（毫秒，默认 `BASH_DEFAULT_TIMEOUT_MS=120000`，最大 `BASH_MAX_TIMEOUT_MS=600000`）、`workdir`、`description`、`run_in_background`。Windows 用 `pwsh` 或 `powershell.exe` 跑 `.ps1`，其他系统用 `bash` 跑 `.sh`。`workdir` 若给出，相对路径相对会话目录，且必须是目录，随即 `set_cwd`。脚本和日志写在 `tempfile.gettempdir()/agent-bash/{session}`，`session` 只保留字母数字和下划线并截到 40 字符，空会话用 `session`。文件名是 `{task_id}.log` 与 `{task_id}.ps1` 或 `.sh`，`task_id` 为 12 位十六进制。脚本在 `Popen` 之前写入。命令在前台 `wait` 结束且输出不超过 `BASH_INLINE_CHARS=30000` 时，删除日志和脚本，正文放进 `output.text`。输出更长时保留日志，删除脚本，`output.text` 只给 `BASH_PREVIEW_CHARS=2000` 的预览和 `output_path`。`run_in_background` 为真，或等待超时，则 `track_background`，进程继续跑，日志和脚本都留下，结果告诉模型用 `read_file` 读该日志。结束时若输出里有 `__AGENT_CWD__` 且该路径是目录，更新会话 `cwd`。环境变量不跨命令保留；每次 `Popen` 复制当前 `os.environ` 并加上 `PYTHONIOENCODING` 和 `PYTHONUTF8`。退出码 1 且命令名是 `grep` / `rg` / `egrep` / `fgrep` / `findstr`（含 `.exe`），或 `git diff` / `git grep`，仍算 `ok=True`。

`memory_search`（`MemorySearchTool`，`memory_tools.py`）：构造参数是 `MemoryRetriever`。工具参数：`query`（最长 512）与 `source_message_ids`（1 到 50 个字符串）至少有一个；`mode` 只能是 `keyword`，默认也是它；`source` 为 `all` / `card` / `history` / `raw`，默认 `all`；`kind` 为 `profile` / `stable_preference` / `ongoing_fact` / `reusable_experience`；`limit` 缺省 10，`MemoryRetriever.search` 再夹到 1–50；`offset` 从 0 起。`execute` 要求 `context.memory_scope` 是 `IdentityScope`，模型不能在参数里另传用户。调用 `self.retriever.search(scope, query, source=..., kind=..., limit=..., offset=..., source_message_ids=...)`。返回前丢掉命中的 `content` 和 `card_snapshot`，截短 `title`、`snippet`、`matched_keywords`、`evidence_refs`。返回条数按 limit/offset 分页，不再按估算 token 或字节预算截断。`output.text` 是 `render_tool_result("memory_search", data)`。此入口不写库。

`memory_read`（`MemoryReadTool`）：同一个 `MemoryRetriever`。参数：必填 `reference`；可选 `query`（最长 512）、`offset`（默认 0）、`limit`（默认 2000，最大 4000）。调用 `self.retriever.read(scope, reference, offset=..., limit=..., query=...)`。`read` 认的前缀是 `card:`、`message:`、`tool:`、`document:`、`manual:`；没有前缀时按主键在 `messages`、`tool_calls`、`memory_cards` 和 `memory_documents` 里反查。卡片正文来自 `read_user_memory` 再 `render_card`。`message:` 读 `messages` 并带相邻消息。`tool:` 读 `result_json.text`；没有正文时用 `error_text`，再没有则渲染 `result_json` 的其余键。`document:` 读 `memory_documents` 后用 `MarkdownDocuments.read(..., persist=False)` 取磁盘正文。`manual:{修订号}` 调用 `MarkdownDocuments.read_revision`，SQL 是 `SELECT content FROM memory_document_versions WHERE document_id=? AND revision=?`。页面在工具内再按预算截短。成功时 `readback_reference=page.reference`。此入口不写库。

`memory_edit`（`MemoryEditTool`，`memory_edit_tool.py`）：构造参数是 `SqliteMemoryStore`（`storage.memory`）和 `MarkdownDocuments`。参数必填 `operation`，取值为 `card_update`、`card_delete`、`manual_get`、`manual_replace`、`manual_restore`。卡片操作还用 `card_id`、`expected_revision`，更新时还用 `title`、`summary`、`content`、`keywords`，经验卡可带 `applicability`、`action`、`outcome`、`limitations`、`outcome_status`，以及 `reason`。手册替换和恢复用 `content`（仅替换）、`expected_hash`、`reason`，恢复另要 `revision`。`execute` 要求 `memory_scope` 是带 `user_id` 的 `IdentityScope`。

卡片操作不在 `execute` 里写 SQL。它要求 `source_message_id` 非空，调用 `SqliteMemoryStore.get`，也就是 `read_user_memory` 的 `SELECT * FROM memory_cards WHERE id=?`，并读 `memory_experiences`、`memory_terms`、`memory_evidence`。scope 或 `status != active` 或修订号不一致则失败。通过后返回 `pending_mutation=MemoryMutationItem`，文本是「卡片修改已接收，将在本轮对话提交时确认」。更新载荷字段为 `operation="update"`、`card_id`、`summary`、`content`、`title`、`keywords`、经验字段、`expected_revision`、`reason_code`（来自 `reason`，默认 `model_memory_edit`，最长 100）。删除载荷只有 `operation="delete"`、`card_id`、`expected_revision`。事实卡禁止填写经验字段，也禁止 `kind`、`subject`、`attribute`、`supersedes_card_id`。`action_operations` 里这两项的策略带 `deferred_commit=True` 和 `precondition_field="expected_revision"`。

手册操作调用 `MarkdownDocuments`。`manual_get` 调用 `read(scope)`。`manual_replace` 调用 `replace_user(scope, content, expected_hash=..., actor="model", reason=..., source_ref="message:{source_message_id}" 或 None)`。`manual_restore` 调用 `restore_user(scope, revision, ...)`，后者先 `read_revision`，再进入同一个 `_replace_user`，`reason` 变成 `restore:{revision}: {reason}`，并允许当前磁盘文件未通过校验。`actor="model"` 且没有 `source_ref` 时 `_replace_user` 拒绝。这两项策略用 `precondition_field="expected_hash"`，没有 `deferred_commit`，所以在 `execute` 返回前就写完。

`use_skill` 和 `schedule` 由外部模块提供，注册进同一个 `ToolRegistry`，走同一条 `ToolHandler.freeze` / `handle_batch` / `dispatch`。`UseSkillTool` 定义在 `agent/core/skills/skill_tool.py`，`ScheduleTool` 定义在 `agent/core/cron/schedule_tool.py`。本文不写它们的内部步骤。派发边界是：它们实现 `Tool.execute`，Action 开启时同样被 `BuiltinToolAdapter.invoke` 调用。`use_skill` 的资源定位在 `agent/core/action/adapters/resources.py` 的 `resource_for`：有本轮 `context.skills` 时取冻结 `SkillRef.content_hash`，否则取 `SkillRegistry.get(name).content_hash`，资源键为 `skill:{name}`。`BuiltinToolAdapter.observations` 在 `use_skill` 成功且 `data.content_hash` 有值时记录这条版本。

`agent/core/tools/__init__.py` 不导入、不注册任何工具。

### 什么时候被加载

只在 `agent/core/runtime.py` 的 `build_runtime` 里装一次。顺序是 `CalculatorTool`、`ReadFileTool`、`WriteFileTool`、`EditFileTool`、`GlobTool`、`GrepTool`、`BashTool`、`UseSkillTool(skills)`、`ScheduleTool(JobStore(data_root / "users"))`。`config.use_memory` 为真时，`MemoryBuilder.build` 返回 `(MemorySearchTool(retriever), MemoryReadTool(retriever), MemoryEditTool(storage.memory, documents))`，再逐个 `tools.register`。`config.use_action` 不新增工具；`build_action_runtime(storage, tools, ...)` 把当时 `list_tools()` 的每个实例放进 `ActionToolCatalog`，并 `sessions.attach_action_commit_hook`。Action 关闭时新建 `ToolDispatch(trace, registry=tools)` 和 `ToolHandler(dispatch, registry=tools)`。`AgentLoop` 只接收这个 `tool_handler`，不接收注册表。`tools.get("memory_read") is not None` 被写进 admission 的 `readback` 开关，这是装配时的布尔值，不在工具执行路径里读库。

进程运行期间没有第二处 `register`。注册表不扫描目录，也不从 SQLite 加载工具定义。

### 什么时候更新

注册表在 `build_runtime` 返回后不再增删。同一次启动里后注册的同名工具会覆盖先注册的，当前装配没有同名。

会变的是进程内状态和工具副作用，都发生在 `execute` 期间：

- `read_file` 完整读完、`write_file` 成功时更新 `_full_reads`。进程退出后标记消失，下一进程必须重新完整读取才能改已有文件。
- `bash` 的 `workdir` 和命令输出的 `__AGENT_CWD__` 更新 `_cwd`。后台或超时的进程进入 `_background`，到 `AgentRuntime.stop` 调用 `stop_background` 才结束。
- `write_file` / `edit_file` 在检查通过后立刻 `_atomic_write` 到调用参数给出的绝对路径。
- `bash` 在启动前写临时脚本和日志；前台短输出结束后删除二者，长输出保留日志，后台或超时保留日志和脚本。
- `memory_edit` 的手册写入在 `replace_user` / `restore_user` / 可能触发版本补记的 `read` 返回前完成。卡片修改只改 `ToolCall.pending_mutation`，SQL 要等本 turn 提交。
- schema 在 turn 开始时由 `ToolHandler.freeze` 收成一份 `ToolSnapshot`，本 turn 的各次迭代共用 `render()` 的结果。模型侧看不到注册表对象，只看到这一份 schema。`ToolRegistry.get_schemas` 仍按 `to_openai_schema` 列出全部工具，只给环境快照审计用。

`ToolDispatch.stop` 只关闭 Action 路径上的线程池。Action 关闭时 `_pool` 为 `None`，这个 `stop` 不碰 bash 进程；bash 进程由前面的 `stop_background` 处理。

## 2. 什么内容落到数据库

### 落了哪些内容、字段是什么

`calculator`、`read_file`、`write_file`、`edit_file`、`glob`、`grep`、`bash` 不执行 SQLite。`read_file`、`glob`、`grep`、`calculator` 也不写业务文件。`grep` 只读被搜索的文件，或读取 `rg` 的标准输出。

磁盘落点：

- `write_file` 和 `edit_file` 写调用参数中的绝对路径。临时文件是同目录的 `原名.agent-tmp`，`os.replace` 后临时名消失。
- `bash` 写系统临时目录下的 `agent-bash/{session}/{task_id}.log` 和对应脚本。短前台命令结束后这两个文件被删掉。
- 手册文件是 `MarkdownDocuments._user_path`：`MemoryBuilder` 把根目录设为 `data_root/memory`（`data_root` 来自 `RuntimeConfig.data_root`，否则是仓库 `ROOT/data`），文件为 `{storage_key}/MEMORY.md`。`_atomic_replace` 在同一目录建临时文件，`fsync` 后 `os.replace`。

`memory_search` 和 `memory_read` 不写 SQLite。它们只读的表，以 `MemoryRetriever.search` / `read` 以及其调用的 `query_user_memories`、`read_user_memory`、`read_revision` 中的 SQL 为准：`memory_cards`、`memory_experiences`、`memory_terms`、`memory_evidence`、`messages`、`sessions`、`tool_calls`、`memory_documents`、`memory_document_versions`。`document:` 读文件时 `persist=False`，不补记版本。

`memory_edit` 的手册路径会写 `memory_document_versions`。写入函数是 `MarkdownDocuments._insert_version`，SQL 为：

`INSERT INTO memory_document_versions (document_id, revision, content, content_hash, actor, reason, source_ref, created_at) VALUES (?,?,?,?,?,?,?,?)`

`replace_user` 和 `restore_user` 都进 `_replace_user`，在 `expected_hash` 等于当前 `disk_hash` 且新内容哈希不同时插入下一修订号，并写 `MEMORY.md`。`actor` 为 `"model"`。`reason` 来自参数；恢复时前缀为 `restore:{revision}: `。`source_ref` 为 `message:{source_message_id}`。`manual_get` 以及 `_replace_user` 内部、Action 开启时 `resource_for` 对非 `card_` 的 `memory_edit` 都会调用 `MarkdownDocuments.read`（默认 `persist=True`）。`_latest` 的 `content_hash` 与当前正文快照的 `content_hash` 不同时，同一次 `read` 也调用 `_insert_version`：文件已存在则 `actor="human"`、`reason="external_edit"`，文件不存在则 `actor="system"`、`reason="bootstrap"`，`source_ref` 为 `None`。

`memory_edit` 的 `card_update` / `card_delete` 在 `execute` 里不写这些表。`pending_mutation` 留在 `ToolCall` 上。真正写入发生在 `SessionStore.commit_turn`：`turn.completed` 且未 `interrupted`、调用 `ok`、`tool_name=="memory_edit"`、`pending_mutation` 非空时，调用 `SqliteMemoryCardMutationService.apply`。`apply` 再调用 `put_user_memory`。`put_user_memory` 的 SQL 是：

- `INSERT INTO memory_cards (id, scope_key, organization_id, tenant_id, user_id, project_id, kind, slot_key, title, summary, content, source_type, source_ref, metadata_json, status, priority, confidence, source_authority, valid_from, valid_until, supersedes_card_id, revision, content_hash, token_count, created_at, updated_at, last_confirmed_at, used_count, judge_count, effective_count, helpful_count, harmful_count, recall_enabled) VALUES (...) ON CONFLICT(id) DO UPDATE SET` 除 `id` 外各列等于 `excluded` 对应列。列清单是该函数 `values` 字典的键，顺序以此处代码为准。
- `DELETE FROM memory_experiences WHERE card_id=?`。种类为 `reusable_experience` 时再 `INSERT INTO memory_experiences VALUES (?,?,?,?,?,?)`，按表定义顺序为 `card_id, applicability, action, outcome, limitations, outcome_status`。
- `DELETE FROM memory_terms WHERE card_id=?`，再 `INSERT INTO memory_terms VALUES (?,?,?)`，顺序为 `card_id, term, normalized_term`。
- `DELETE FROM memory_evidence WHERE card_id=?`，再 `INSERT INTO memory_evidence VALUES (?,?,?,?,?,?,?,?)`，顺序为 `card_id, source_type, source_id, source_revision, source_path, source_hash, excerpt, observed_at`。
- `INSERT INTO memory_card_versions VALUES (?,?,?,?)`，顺序为 `card_id, revision, snapshot_json, changed_at`。

`card_delete` 走同一条 upsert：`apply` 把 `status` 写成 `deleted`、修订号加一。`apply` 写进卡片的 `source_type` 是 `memory_edit`，`source_ref` 是来源用户消息 id。Action 开启时，同一事务里在 `apply` 之前还有 `ActionTurnCommitHook.before_commit`，成功应用后 `record_mutation` 更新 action 账本；账本表不在这里展开。

工具调用记录本身也不由 `ToolDispatch` 插入。`dispatch` 只返回 `ToolCall`。`SessionStore.commit_turn` 调用 `insert_session_facts`（`agent/core/storage/sqlite/execution_store.py`）时，才把本会话的 `tool_calls` 写入：

`INSERT INTO tool_calls` 写入 `tool_call_id, session_id, turn_id, tool_name, status, created_at, provider_tool_call_id, readback_reference, error_text, effect_state, finished_at, duration_ms, arguments_json, result_json`。参数只存 `arguments_json`。结果只存 `result_json`，其中 `text` 回注模型。`pending_mutation`、`action_trace`、`arguments_raw` 和除 `effect_state` 以外的 Action 证据不落这张表。同一次提交把 `build_tool_message` 产生的 `role="tool"` 消息写入 `messages`（`message_id, session_id, turn_id, seq_id, role, content_text, source_type, created_at, message_json`），`source_type` 为 `tool_observed`。已存在且这些列不同时抛 `AuditConflictError`，不覆盖。

`use_skill` 的 `execute` 不写 SQLite。技能版本行是启动时 `SkillRepository.record` 的事，不属于这次工具执行。`schedule` 的任务目录由 cron 的 `JobStore` 持有，本文不写它的文件或表。

### 什么时候落库、为什么落库

手册版本在 `manual_replace`、`manual_restore` 的 `execute` 里立刻插入，因为这两项没有 `deferred_commit`，哈希前置条件在 `_replace_user` 里核对，写完才把新哈希返回给模型。`read` 的补记发生在当前正文快照的 `content_hash` 与库里最新 `content_hash` 不同时，先把磁盘上这一版写进 `memory_document_versions`。

卡片行要等 `commit_turn`，且 turn 必须完成且未被中断。工具返回时只说明「将在本轮对话提交时确认」。turn 失败、中断、或该次调用 `ok` 为假时，`commit_turn` 不调用 `apply`，卡片表不变。这样一次对话里的暂存修改和轮次事实同一事务提交；Action 开启时租约也在这个事务里核验，避免执行当时就改卡片、轮次却没提交。

`tool_calls` 与 `role="tool"` 的 `messages` 同样在这次 `commit_turn` 写入。`AgentLoop` 自己声明不写磁盘，持久化在 Gateway 调用的 `SessionStore`。落这张表是为了把一次调用的参数和结果做成不可变事实，供以后按 `tool:{id}` 读取；工具模块不在 `execute` 里做这件事。

Action 账本的写入时机是 `_prepare`、`settle` 和轮次提交钩子。那是受控执行的占用和回放记录，表结构不在本模块。

### 什么时候被读出来用

`memory_search` 在模型调用它时读上面的检索表，把截短后的命中放进工具结果，供下一轮模型决定要不要 `memory_read`。`memory_read` 按引用再读对应行或文件，正文进 `output.text` 回注。`readback_reference` 被 `AgentLoop` 用来钉住这次读回。成功的 `memory_read` 且引用以 `card:` 开头时，`_record_manual_memory_exposure` 还会把曝光暂存在当前用户消息的 `metadata["memory_exposures"]` 上，随 `commit_turn` 交给 `SqliteMemoryCardDecisions.record_exposure`。搜索摘要不走这条曝光。曝光计数的规则属于 memory，这里只标明触发点是这条工具结果进入了实际请求。

卡片写入之后，下一次 `memory_search` / `memory_read` / `SqliteMemoryStore.get` 通过 `read_user_memory` 和 `query_user_memories` 读到新修订。`memory_card_versions` 由 `SqliteMemoryStore.history` 按 `card_id` 读取，`memory_edit` 自身不调用 `history`。

手册写入之后，`manual_get` 的 `read` 返回当前正文、`disk_hash` 和 `revision`。历史正文由 `memory_read` 的 `manual:{revision}` 经 `read_revision` 读出。`replace_user` 用 `_latest` 的 `SELECT revision, actor, content, content_hash FROM memory_document_versions WHERE document_id=? ORDER BY revision DESC LIMIT 1` 决定下一修订号。

已提交的 `tool_calls` 在两处被读：`SessionStore` 按 `session_id` 取这些列恢复会话；`MemoryRetriever` 在 `source` 含 `raw` 的搜索里扫 `error_text`、`arguments_json` 和 `result_json`，并在 `tool:{tool_call_id}` 时取出 `result_json.text` 作为原文。搜索 SQL 排除 `tool_name LIKE 'memory_%'`，所以记忆工具自己的调用记录不进这路关键词搜索。

`calculator`、文件工具、`grep`、`bash` 没有自己的结果表。它们的输出只活在当次 `ToolCall.result_json` 里，`text` 回注模型；若该轮后来被 `commit_turn` 提交，才随 `result_json.text` 成为上面的可检索事实。bash 留下的临时日志由后续 `read_file` 按结果里的绝对路径再读，不经数据库。

## 3. 这个模块为什么出现

### 出现的理由

本进程要替模型做有边界的本机和记忆操作，并把结果以工具消息送回去，直到模型给出纯文本或迭代到顶。`AgentLoop` 的循环就是这个：有 `tool_calls` 就 `handle_batch`，把 `ToolCall` 回注，再请求模型。

`BaseModel.chat` 只接受 schema。模型返回的是 `ToolCallRequest` 的名字和参数，进程再用 `ToolRegistry.get` 或 `BuiltinToolAdapter` 找到唯一的 `execute`。参数校验、绝对路径、完整阅读标记、会话工作目录、后台进程、记忆 scope、以及可选的 Action 租约，都发生在这次查找之后。`calculator_tools.py` 写明这个工具用来走通「模型发起调用、注册表分发、结果回注」。其余内置工具挂在同一条链上，循环里没有按工具名分叉。

`Tool` 上的 `action_policy` 让同一批实例在 `use_action` 打开时进入账本和 PRE/POST，关闭时仍走 `_dispatch_basic`。工具实现不用改两套入口。`build_action_runtime` 拒绝没有定级的工具，避免未声明的名字在受控路径上被静默执行。

### 和同类别实现为什么选它

本仓库里的 bash、文件、grep、calculator、memory 都是 `Tool` 子类，在 `build_runtime` 里 `register` 进同一个 `ToolRegistry`。`AgentLoop` 不导入这些类。它在 turn 开始时调用一次 `tool_handler.freeze`，之后每轮只调用 `tool_handler.handle_batch`。因此新增或关闭一个内置工具的位置是装配时的 `register`，以及 Action 打开时该工具自己的 `action_policy`，而不是在循环里接一个 Python 函数。

这条路径被选中，是因为模型接口没有进程内函数指针。`to_openai_schema` 是唯一发到 `model.chat` 的工具描述；名字必须先存在于注册表或 Action 目录里，`_dispatch_basic` 才能 `execute`。未注册的名字变成错误结果回注，不会落到任意可调用对象上。读标记、工作目录和 `memory_scope` 也只能由进程在 `execute` 的 `context` 里附上，模型参数里没有这些字段。

Skill 是另一类材料，证据在装配和调用点，不在外部工具协议。`SkillRegistry` 保存的是技能说明。`AgentLoop._freeze_skills` 每 turn 调用一次 `freeze`，得到 `SkillSnapshot`（`SkillRef` 里有摘要材料和正文）。`RuntimeDescription` 把 `tools.list_tools()` 和 `skills.list_skills()` 分成两项。技能步骤没有自己的 `Tool.execute`。模型要正文时，调用已经注册的 `use_skill`。`UseSkillTool.execute` 从本轮冻结的 `SkillSnapshot.render_loaded` 取出正文，放进 `ToolCallResult.output.text`，并带上 `content_hash`。`skill_tool.py` 写明：技能调用复用工具调用链路，循环不为 Skill 另开分支；可加载范围等于这份冻结快照。因此内置工具的 `execute` 做完事情并返回结果，`use_skill` 的 `execute` 把说明文本回注，事情仍由后续迭代里的其他工具或纯文本完成。`schedule` 同样只是注册进这张表的外部 `Tool`，派发不再分叉。
