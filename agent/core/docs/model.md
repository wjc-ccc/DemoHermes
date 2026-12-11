# Model

对话模型接入层。`agent/core/model/` 把 DeepSeek、Claude、豆包收成同一个 `chat()`，由 `ModelRegistry` 按 `MODEL_PROVIDER` 选出默认实例。本包不写 SQLite。密钥和 `MODEL_PROVIDER` 的读取发生在 `agent/core/provider.py` 导入时，下面只把它当作本模块的加载入口。

## 1. 这个模块怎么做

### 数据怎么流动

`build_runtime`（`agent/core/runtime.py`）在未传入 `model_registry` 时调用 `ModelRegistry.default()`，再 `models.get()` 取出默认实例。这个实例交给 `AgentLoop`，并交给 `ModelAnchorBuilder`。`use_memory` 为真时，`MemoryBuilder.build` 再 `models.get()` 一次，拿到的是同一对象，传给 `MemoryExtractor`。

主对话只走 `AgentLoop._chat_with_retry`。它先调用 `prepare_model_messages`，再调用 `self.model.chat(messages, tools=...)`。`tools` 为 `None` 时本轮不带工具 schema。返回值是 `agent/types/model.py` 的 `ModelResponse`：`text`、`tool_calls`（`ToolCallRequest` 列表）、`finish_reason`、`usage`、`raw`。`raw` 的字段配置是 `exclude=True`，序列化时丢掉。

`AgentLoop.run_turn` 的每一轮迭代先 `perception.build`。压缩锚点要调模型时，入口是 `ModelAnchorBuilder._call_model`：`tools=None`，并附带 `structured_call_options`。这次调用记入 `PerceptionTrace` 的 `auxiliary_calls`，`purpose` 为 `"anchor"`。锚点算法本身不在本文展开。

然后才是主调用。`LoopConfig.model_retries` 默认 2，所以一次主调用最多 3 次尝试。每次异常（含空回复：无文本、无工具调用、且 `finish_reason != "length"`）都记一条 `ModelCallSnapshot`，`purpose` 默认 `"main"`，两次尝试之间睡眠 `0.5 * (attempt + 1)` 秒。`finish_reason == "length"` 不在这里重试，`run_turn` 把它记成失败轮次 `model_output_truncated`。

有工具调用时，`run_turn` 用 `build_assistant_message` 把文本和 `ToolCallRequest` 写入会话，执行工具后再 `continue`。下一轮迭代仍走同一个 `_chat_with_retry`，这就是工具回合。纯文本则结束本轮。

另外两处调用入口，算法不展开：

- `MemoryExtractor._request`：后台提炼，`MemoryReviewWorker` 在轮次提交之后调用，`purpose` 为 `"memory"`。

`llm_request` / `llm_response` 经 `AgentLoopTrace.emit` 进 `EventBus`，由 HTTP SSE 向外推。事件总线不写 SQLite。

### 内部逻辑和组成部分

共同基类是 `agent/core/model/baseStructure.py` 的 `BaseModel`。子类实现 `chat(messages, tools=None, **kwargs) -> ModelResponse`。类属性 `name` 是注册名，`supports_images` 默认 `False`。消息约定为 OpenAI 风格 `role`/`content`，工具 schema 约定为 OpenAI function calling。

`agent/types/model.py` 的 `ToolCallRequest` 有 `id`、`name`、`arguments`、`arguments_raw`。`ModelResponse.has_tool_calls` 看 `tool_calls` 是否非空。

`ModelRegistry`（`agent/core/model/registry.py`）用 `name` 存实例。`register` 在 `as_default=True` 或当前还没有默认名时更新 `_default_name`。`default()` 始终注册三个实例：

- `os.getenv("MODEL_PROVIDER", "deepseek")` 去掉空白并小写。
- `DeepSeekModel`：`as_default` 为真，当取值不是 `claude` 也不是 `doubao`（未设置、拼写其他值都落在这里）。
- `ClaudeModel`：取值等于 `claude` 时成为默认。
- `DoubaoModel`：取值等于 `doubao` 时成为默认。

先注册的 DeepSeek 会暂时占住默认名，随后匹配的 `as_default=True` 把它覆盖。生产路径只调用无参 `models.get()`，因此用到的是这个默认实例。`get(name)` 按注册名精确查找，找不到抛 `KeyError`。无参且 `_default_name` 为空时，才会用 `provider.MODEL` 对注册名前缀匹配（例如 `deepseek-v4-flash` 对上 `deepseek`），再不行就取第一个已注册实例。`default()` 总会写下默认名，这条前缀分支在正常装配里走不到。

三个 provider：

- `DeepSeekModel`（`deepseek.py`）继承 `BaseModel`，`name = "deepseek"`。`__init__` 用 `provider.DEEPSEEK_API_KEY` 和 `DEEPSEEK_BASE_URL` 构造 `openai.OpenAI`，`model_name` 来自参数或 `provider.MODEL`。`chat` 调 `client.chat.completions.create`。工具参数 JSON 解析失败时记日志，`arguments` 置为 `{}`，`arguments_raw` 保留原文。`usage` 取 `response.usage.model_dump()`。`supports_images` 保持 `False`。
- `ClaudeModel`（`claude.py`）继承 `BaseModel`，`name = "claude"`。不建长期客户端，每次 `httpx.post` 到 `{base_url}/v1/messages`，超时 120 秒，默认 `max_tokens` 4096。请求头是 `x-api-key`、`anthropic-version: 2023-06-01`。密钥在未显式传入时取 `ANTHROPIC_API_KEY or DEEPSEEK_API_KEY`。地址默认 `ANTHROPIC_BASE_URL`，再默认 `https://api.anthropic.com`。出站把 `system` 提到顶层，把 assistant 的 `tool_calls` 转成 `tool_use`，把相邻 `role=tool` 合并成一条 user 的 `tool_result`。入站把 `tool_use` 收成 `ToolCallRequest`，`stop_reason` 映射为 `finish_reason`：`end_turn`→`stop`，`tool_use`→`tool_calls`，`max_tokens`→`length`。非 200 抛 `RuntimeError`，正文截断到 300 字。图片块只接受 `data:image/...;base64`。`supports_images`：环境变量 `MODEL_SUPPORTS_IMAGES` 为 `1`/`true`/`yes` 时为真；未设置时，仅当 `base_url` 正好是 `https://api.anthropic.com` 为真。
- `DoubaoModel`（`doubao.py`）继承 `ClaudeModel`，`name = "doubao"`。只改密钥和地址：`DOUBAO_API_KEY or ""`、`DOUBAO_BASE_URL` 或类内默认 `https://ark.cn-beijing.volces.com/api/plan`。HTTP、消息转换和响应解析都用 `ClaudeModel.chat`。显式传入的密钥是空字符串时不会再退回 DeepSeek 密钥。默认方舟地址不是官方 Anthropic 主机，所以未设置 `MODEL_SUPPORTS_IMAGES` 时 `supports_images` 为假。

`structured_call_options`（`call_options.py`）只在 `model_name` 以 `deepseek` 开头时返回内容：provider 名是 `claude` 或 `doubao` 时给出 `{"thinking": {"type": "disabled"}}`，provider 名是 `deepseek` 时给出 `{"extra_body": {"thinking": {"type": "disabled"}}}`。`ClaudeModel.chat` 用 `setdefault` 写入 body，随后 `body.update(kwargs)`。`DeepSeekModel.chat` 把这份 `extra_body` 和调用方的 `extra_body` 合并。锚点、提炼在调用 `chat` 时还会再解包一次同一函数。`model_name` 不以 `deepseek` 开头时，该函数返回空字典。

`prepare_model_messages`（`media_messages.py`）只被 `_chat_with_retry` 使用。它删掉消息上的 `_images`。`supports_images` 为假，或没有图片时，其余字段原样送出。为真时，只读取 `channel.media.MEDIA_ROOT` 之下、MIME 属于 `MediaConfig.image_mimes`、大小不超过 `MediaConfig.max_bytes` 的文件，临时编成 `data:{mime};base64,...` 的 `image_url` 块。读失败则在文本后追加 `[图片读取失败: ...]`，不把 base64 留在会话对象里。

`provider.py` 在导入时 `load_dotenv(ROOT / ".env")`，并绑定：

- `DEEPSEEK_API_KEY`、`DEEPSEEK_BASE_URL`（默认 `https://api.deepseek.com`）
- `ANTHROPIC_API_KEY`、`ANTHROPIC_BASE_URL`（默认 `https://api.anthropic.com`）
- `DOUBAO_API_KEY`、`DOUBAO_BASE_URL`（默认 `https://ark.cn-beijing.volces.com/api/plan`）
- `MODEL_PROVIDER`（默认 `deepseek`）、`MODEL`（默认 `deepseek-v4-flash`）

`MODEL_PROVIDER` 选哪一套密钥和哪一个 `chat` 实现。`MODEL` 是请求体里的模型名，三个类都把它放进 `self.model_name`。

`JEVMODEL_*` 不属于这三个对话模型。`build_context_judge` 在有 `JEVMODEL_API_KEY` 时构造 `SystemOneContextJudge`，供 Perception 的上下文准入使用；没有 key 时返回 `None`。`build_experience_judge` 用 `MEMORY_JEV_API_KEY` 或回退到 `JEVMODEL_API_KEY`，构造 `SystemOneExperienceJudge`，供记忆经验评判使用。`agent/core/model/` 不读取、不注册 JEV。

### 什么时候被加载

导入 `agent.core.provider`（`registry.py` 顶层 `from ..provider import MODEL` 就会触发）时执行一次 `load_dotenv`，密钥、`MODEL`、`MODEL_PROVIDER` 绑成模块常量。

进程装配时，`build_runtime` 调用 `ModelRegistry.default()`。三个类的 `__init__` 在这里执行：DeepSeek 创建 `OpenAI` 客户端，Claude 和豆包只保存密钥、地址和 `model_name`。此刻没有 HTTP 请求。

`models.get()` 在 `build_runtime` 里执行一次，决定 `AgentLoop.model` 和 `ModelAnchorBuilder._model`。`MemoryBuilder.build` 再取一次，决定提炼所用的实例。`AgentRuntime.describe` 读的是已经注入的 `loop.model.name`。

真正发请求的时机：

- 用户回合里，每一轮迭代的主模型调用，以及该次调用内部的重试。
- 同一回合里模型返回工具调用之后的后续迭代（工具回合），仍是 `_chat_with_retry`。
- `perception.build` 期间，锚点需要模型时的 `ModelAnchorBuilder._call_model`。
- 轮次已经提交、记忆审查作业跑起来之后的 `MemoryExtractor._request`。

### 什么时候更新

注册表和模型实例在 `default()` / `__init__` 之后不再更新。没有重新读 `.env`、没有替换 `api_key` 或 `model_name` 的路径。`OpenAI` 客户端和 Claude/豆包保存的密钥都停留在构造时拿到的值。

`ModelRegistry.default` 里的 `MODEL_PROVIDER` 用的是调用当时的 `os.getenv`，而密钥和 `MODEL` 用的是 `provider` 导入时已经绑定的常量。要换 provider、模型名或密钥，需要新进程再次导入 `provider` 并再次 `default()`。一次 `build_runtime` 里，Loop、锚点和记忆共用 `get()` 返回的那个默认实例；按名字另取其他 provider 的生产调用点不存在。

## 2. 什么内容落到数据库

`agent/core/model/` 里没有 SQLite 连接，也没有 `INSERT`。模型包自己不落库。下面是调用方把模型名、token、请求和响应写进表的位置。列名以 `001_runtime.sql` 经 `010_storage_contract.sql` 重命名后的写入语句为准：`turns.payload_json` 现为 `turn_json`，`turns.completed_at` 现为 `finished_at`，`turns.error_code` 现为 `error_text`，`messages.payload_json` 现为 `message_json`。`tool_calls` 不再使用整包 JSON，事实写在独立列。`traces.payload_json` 和 `jobs.result_json` 没有被这次重命名改掉。

### 落了哪些内容、字段是什么

主回合的模型尝试进 `turns`，由 `insert_turn`（`agent/core/storage/sqlite/execution_store.py`）写入。

列 `input_token_count`、`output_token_count` 来自 `TurnRecord` 的同名字段。`Gateway._run_turn` 把它们设成 `PerceptionTurnTrace.input_token_count` / `output_token_count`。这两个属性只把各次 build 的 `model_calls` 相加，不含 `auxiliary_calls`。任一主调用缺 token 时，对应列是 `NULL`。`normalized_usage` 的规则是：输入优先 `usage.prompt_tokens`，否则 `input_tokens` 再加上 `cache_read_input_tokens` 与 `cache_creation_input_tokens`；输出优先 `completion_tokens`，否则 `output_tokens`。原始 `usage` 字典原样留在快照里。

`turn_json` 是整份 `TurnRecord`。其中 `perception_trace` 是 `PerceptionTurnTrace.model_dump`。和模型调用直接相关的是 `builds[]`：

- `calls[]`：每次真实调用的 purpose（main 或 anchor）、attempt、provider、实际 model、duration_ms、finish_reason、error 和完整原始 usage。
- 主模型与 Anchor 依 purpose 区分，主回合合计只包含 main；缺失用量保持 null。
- 不保存请求 messages、工具 schema、重复归一化计数、响应 ID 或 fingerprint。最近主模型原始 usage 另作为 `Session.latest_model_usage` 运行状态随会话持久化。

快照里没有模型回复正文。回复正文走消息表：`build_assistant_message` 把 `ModelResponse.text` 放进 `content_text`，把工具调用的 `id`、`name`、`arguments_raw` 放进 `metadata.tool_calls`。`insert_session_facts` 写入 `messages` 的 `message_id`、`session_id`、`turn_id`、`seq_id`、`role`、`content_text`、`source_type`、`created_at`、`message_json`。同一事务里的 `tool_calls` 行是工具执行记录（命令、结果、助手正文和参数列），不是 provider 的 HTTP 响应体。

记忆提炼成功时，`MemoryReviewCommitter` 调用 `put_trace`。`traces.payload_json` 是 `MemoryTrace.model_dump_json(exclude={"items"})`，里面有 `model_calls`（同样的 `ModelCallSnapshot` 字段，`purpose` 为 `"memory"`）。`trace_items` 存的是卡片提案的 `ai_json` / `runtime_json`，不是这次 HTTP 正文。同时 `complete_job` 把含这份 trace 的 `review` 写入 `jobs.result_json`。

提炼失败时，`MemoryReviewWorker` 调用 `SqliteJobStore.fail`。若异常带 `model_calls` 或 `raw_response`（模型输出文本），则写入 `jobs.result_json` 的 `failure_history[].details`，键为 `model_calls` 和 `raw_response`。这是回复文本会进库的失败路径；成功路径不把 `raw` 写入。

经验曝光：`SqliteSessionStore.commit_turn` 对用户消息 `metadata.memory_exposures` 调用 `SqliteMemoryCardDecisions.record_exposure`。`memory_card_decisions.model_key` 是 `experience_model_key` 的 `"{name}:{model_name}"`。`result_json` 里是曝光上下文，不是模型 HTTP 体。同代际首次曝光还会把 `memory_cards.metadata_json` 的 `stats_model_key` 设成这个 `model_key`。


`AgentRuntime.on_turn_committed` 调用 `EnvironmentSnapshotter.capture` 时传入的 `model_name` 是 `None`。因此 `turns.environment_json` 里 `runtime.model_name` 在这条路径上是空的。模型身份以 `perception_trace` 里的 `provider` 和 `model` 为准。

### 什么时候落库、为什么落库

`Gateway._run_turn` 在 `run_turn` 返回后组 `TurnRecord`，无论本轮成功、模型最终失败还是输出被截断，都调用 `SqliteSessionStore.commit_turn`。提交失败则回复仍返回，并在出站 metadata 里标 `persistence_error`，同时不调用 `perception_trace.finish`。成功后才 `finish`，内存里的待提交轨迹挪进滚动窗口。

这样写是为了让已经发生的主调用和锚点调用留在轮次事实上：重试过程中的失败尝试也在 `model_calls` 里，调试接口和经验曝光边界要靠 `builds`。聚合 token 列让轮次行不必先解析 JSON 就能带上主调用用量。助手正文进 `messages`，是因为下一轮和记忆提炼读的是会话消息，不是 provider 原始响应。

记忆侧在审查作业完成或失败时写 `traces` 和 `jobs.result_json`，用来留下这次提炼调用的用量和失败原文。`memory_card_decisions.model_key` 在轮次提交的同一事务里写下，用来把经验曝光计数绑到当时的主模型，而不是绑到 JEV 判官。

### 什么时候被读出来用

`SqliteExecutionStore.get_turn` 从 `turn_json` 取出 `perception_trace`。`FrontierHttpServer` 的调试轮次接口返回它；调试 trace 接口优先用这份已落库的 trace，按 `iteration` 选出 `build`（含 `messages` 和 `model_calls`）。内存里的 `PerceptionTrace.get` 只在库里还没有该轮时作后备。

`SqliteExecutionStore.get_record` 把 `turn_json` 还原成 `TurnRecord`。`MemoryReviewWorker` 用它取待提炼轮次。`MemoryFeedback` 在曝光上下文缺少 `after_seq` 时，读 `perception_trace.builds` 里对应该迭代的 `records` 来补边界。

`trace_modules._read_perception` 读 `turn_json` 的 perception 指标做观察页。`_read_memory` 经 `SqliteTraceStore._get_with_conn` 读 `traces.payload_json`；观察行展示的是 trace 条目，不单列 `model_calls`，但载荷里仍然有这些调用。

`jobs.result_json` 的 `failure_history` 在 `complete_job` 和再次 `fail` 时被读出并续写。`memory_card_decisions.model_key` 被 `pending_usage` 按模型过滤，供 `MemoryFeedback` 取未评判曝光；检索统计用卡片上的 `stats_model_key` 对齐同一主模型。

## 3. 这个模块为什么出现

### 出现的理由

Loop 需要的是文本、工具调用、结束原因和用量，三家协议并不相同。DeepSeek 走 OpenAI Chat Completions。Claude 和豆包走 Anthropic Messages：system 在顶层，工具是 `tool_use` / `tool_result`，结束原因用 `stop_reason`。豆包是方舟 Agent Plan 上的同一套 Anthropic 协议，密钥和地址单独配置，所以它是 `ClaudeModel` 的子类，而不是第四套 HTTP。

把转换放在 provider 的 `chat()` 里之后，`AgentLoop` 只持有一个 `BaseModel`，重试、空回复判定、工具回合和 `ModelCallSnapshot` 都不用分支协议。新增一家时在 `ModelRegistry.default` 注册一行，Loop 的调用点保持 `self.model.chat`。

图片也按这个边界切：会话里只留路径引用，`prepare_model_messages` 在发出前才读盘。DeepSeek 默认不带图；Claude 仅在官方主机或显式打开 `MODEL_SUPPORTS_IMAGES` 时带图；豆包默认不带图。

### 和同类别实现为什么选它

同类别是本仓库里的三个对话 provider，分流键是 `MODEL_PROVIDER`，不是把某一家写死。

| 条件 | 默认实例 | `chat` 实现 | 密钥与地址 |
| --- | --- | --- | --- |
| `claude` | `ClaudeModel` | `httpx` 直连 `/v1/messages` | `ANTHROPIC_API_KEY`（空则 `DEEPSEEK_API_KEY`）、`ANTHROPIC_BASE_URL` |
| `doubao` | `DoubaoModel` | 继承 `ClaudeModel.chat` | `DOUBAO_API_KEY`、`DOUBAO_BASE_URL` |
| 其他值，含未设置 | `DeepSeekModel` | `OpenAI` 的 `chat.completions.create` | `DEEPSEEK_API_KEY`、`DEEPSEEK_BASE_URL` |

三个实例都会注册。未选中的两家留在表里，生产代码不用名字去取。请求里的模型名一律是 `MODEL`，所以可以用 DeepSeek 模型名打到方舟或 Anthropic 兼容地址；此时 `structured_call_options` 才会按 provider 名关掉 `deepseek` 模型名上的 thinking。

HTTP 放在各自的 `chat()`，是因为出站消息形状、工具 schema、结束原因和错误文本都不同。`AgentLoop._chat_with_retry` 只负责准备消息、限次重试、记 `ModelCallSnapshot`。协议分支若写在 Loop 里，工具回合和锚点、提炼、合并都要各写一遍转换。

JEV 的 System One 是准入判官和经验判官的另一套 POST，模型名来自 `JEV_MODEL`，不进入 `ModelRegistry`，也不实现 `BaseModel.chat`。对话默认模型仍然只在 DeepSeek、Claude、豆包三者里选。
