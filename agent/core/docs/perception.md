# Perception

Perception 是模型输入的唯一构建入口，固定执行加载、分级和消息组装。输出遵循 model 模块的统一消息与工具接口；Claude/Doubao 在模型实现中转换为 Anthropic 协议，Perception 不提供 provider 输出模式。

## Token 用量契约

所有 token 用量都来自 API 响应的原始 `usage`。主模型、Anchor 和记忆提炼调用保留服务端返回的全部字段，包括缓存命中、缓存创建及嵌套明细；没有返回用量时保持未知。

项目不再提供本地 tokenizer、字节代替 token 的估算器或估算指标。不存在 schema 计费、消息预算预扣、预计剩余额度、估算节省量、按估算值拒绝请求或裁剪记忆工具结果的逻辑。字符数、条目数、分页和来源完整性检查仍按各自的实际单位工作。

## 数据怎么走

1. Gateway 冻结 memory，Loop 冻结 skills 和 tools。Loop 在本轮用户消息后追加 `role=user, source_type=system_injected` 的冻结经验，随消息表持久化，再在每次迭代调用 `build`。用户原文不改写。
2. `load` 校验来源、已有 Anchor 覆盖账本，转换为 `ContextItem`。
3. `grade` 保留 P0/P1，根据最近主模型响应的真实 input 用量执行准入和历史压缩。
4. `build` 返回最终 messages、原样工具 schema、非 token 的结构指标和来源记录。
5. Loop 保存更新的 Anchor、准入定案，调用模型，将原始 API usage 记录在调用摘要，并更新类型化的 `Session.latest_model_usage`，包含来源消息、provider 和 model。新消息不再写入 `metadata.usage`。

### load：收成同一种原子

非历史来源按固定顺序变成 `ContextItem`，`seq` 从 0 递增：

| 顺序 | kind | 优先级 | 来源 |
| --- | --- | --- | --- |
| 1 | `system_prompt` | P0 | `systemPrompt`，始终有 |
| 2 | `memory_manual` | P0 | `MemorySnapshot.render_manual()`；没有这块或正文为空就不加 |
| 3 | `skill` | P0 | `SkillSnapshot.render()` 的摘要块；没有可见技能时 `render()` 为空，不加。技能正文不在这里 |
| 4 | `ephemeral` | P0 | 渠道临时提示；空则不加 |

历史来自 `session.messages`，但不是原样全塞进去。

- 最后一条真实 user 是 P0。它后面的冻结经验、assistant / tool 是 P1。更早的整段历史是 P2。
- 以真实 user 为界切成轮次。来源为 `system_injected` 的 user 消息标为 `memory_experience`，不会另起一轮；同一轮的经验、assistant 和 tool 一起保留或压缩。新轮次不会删除或替换旧轮次的经验。
- `status=failed` 且不是 user 的消息默认不进入上下文。例外：这条失败助手消息带了 `tool_calls`，并且后续观察里至少有一条以 `工具执行失败` 开头。这时请求和这些观察一起留下，避免模型看见半截协议，也避免把已经失败的调用弄丢。
- 能对上 `session.tool_calls` 的工具消息，带上 `tool_status` 和 `action_evidence.effect_state`。这些状态保留用于事实追溯；Admission 不再根据后续同名调用直接裁剪旧结果。

已存 Anchor 只在 `anchor_config.enabled`（默认 true）时读取。校验失败就当这次没有 Anchor，错误码留在指标里，Session 上的旧载荷先不动。没有合格的结构化 Anchor 时，若 `session.summary` 里还有旧的 `<context-anchor>` 五槽文本，只解析成下一次生成的种子，不建立覆盖，也不单独变成一条消息。当前代码没有写入 `summary` 的路径。

`session.context_verdicts` 原样带进 load。损坏的单条定案在 Session 恢复时已经丢掉。

当前加载器不产生 P3。grade 里仍有 P3 分支：放得下就在末尾加一条只含 handle 的 `<lazy-context>`，放不下就丢。现有来源走不到这里。

### grade：保留、准入与历史压缩

P0/P1 全部保留。非历史快照即使经配置归入 P2，也保留正文；只有历史 P2 进入轮次准入和 Anchor 压缩，已有 Anchor 单独处理。每次构建先执行准入，处理未被 Anchor 覆盖、符合长度和轮龄条件的 P2 工具结果，不设最低用量门槛；已有定案复用。继续使用 keep / trim / defer、相关度、判官和读回钉住规则。档位信号为最近主模型的真实 input 用量除以配置的压缩阈值；这不是本次待发请求的预计占用率。缺失 API usage 或压缩阈值为 None 时使用基础档，仍会判断新候选。投影只检查正文是否确实缩短，不计算 token 节省。

压缩读取 `Session.latest_model_usage.usage`。每次主模型响应都替换该状态；新响应没有 usage 时保存空字典，终局 API 失败时清空状态，不复用旧值。Anchor 等辅助调用不会更新它。状态随 Session 保存，旧会话仅在字段不存在时从最后一条 assistant 的 `metadata.usage` 兼容恢复；显式 null 不回读历史。OpenAI 兼容协议使用 `prompt_tokens`；Claude 协议的总输入由 API 返回的 `input_tokens`、`cache_read_input_tokens` 和 `cache_creation_input_tokens` 相加。嵌套 cached_tokens 已包含在 prompt_tokens 中，不重复相加。

真实 input 达到 `compression_trigger_tokens` 时，把尚未覆盖、且不属于最近 `keep_recent_turns` 轮的完整历史前缀交给 Anchor。不能依据长度预判压缩后的 token 数，也不因 Anchor 本地长度重压。Admission 与 Anchor 顺序执行：先应用准入投影，再检查 Anchor 触发条件；同一轮可先裁剪工具结果，再生成或扩展 Anchor。Anchor 使用准入后的历史投影，来源校验和覆盖 digest 仍关联原文。Anchor 失败时保留准入后的历史，不丢弃 Session 原文。

生成器按 `AnchorConfig.max_attempts` 重试（默认最多两次），继续校验结构、来源和失败事实。生成失败时使用完整原文回退，不根据本地预算决定是否拒绝。P3 handle 原样组装，不再按估算成本丢弃。

API usage 是上次请求的测量，不能预先证明下一次请求是否符合提供商窗口；超窗错误由 API 返回。

Trace 的 `cache_hit_rate` 在提交轨迹时计算并存列，内存窗口与 iteration 详情沿用相同口径：主模型所有调用（含重试）的缓存读取输入 token 合计除以总输入 token 合计，不包含 Anchor 等辅助调用。详情同时展示所选 iteration 的主模型汇总和每次 API 调用的命中率。缓存读取兼容 `prompt_cache_hit_tokens`、`cache_read_input_tokens` 和 `prompt_tokens_details` / `input_tokens_details` 中的 `cached_tokens`；缓存创建计入总输入，不计入命中。任一调用缺少用量或缓存字段、计数无效、总输入为零时显示 `—`，显式零命中显示 `0.0%`。原始 usage 保持不变。

当前端已更新、后端进程尚未重启而未返回派生字段时，详情 API 适配层使用已保存的原始 usage 按同一规则补算所选 iteration 与各次调用的缓存命中率。

感知统一保存到 `perception_traces`，一轮一行，与前端列表对应：汇总指标直接存列，构建和调用明细在 `builds_json`，主模型完整输入在每次实际调用时写入同一行的 `request_contexts_json`，按 `turn_id / iteration / purpose / attempt` 定位。Loop 在媒体准备后捕获输入；Claude/Doubao 在协议转换后、发送前保存实际请求正文，DeepSeek 在 SDK 调用前保存完整参数。快照深拷贝，重试分别保存，不读取当前会话重新拼装。它不进入列表或默认质量摘要；每次主模型调用的“查看完整上下文”点击后通过 `/api/debug/traces/perception/context` 按需读取，提供上下文阅读、原始请求和技术详情。阅读视图包含 system、消息顺序、工具调用及返回、工具定义和请求参数；原文保留完整 JSON，不截断正文、不主动加载外部图片。接口沿用 debug 开关、Origin 和 Bearer 鉴权。

记录失败调用的当时输入，但不声称服务端已接收；请求头和认证凭证不保存。输入证据独立于轮次提交，轮次提交失败也不丢弃已经发生的调用证据。没有快照的旧调用明确显示未保存，不转换或补造历史上下文。后台 Memory Job、Anchor 等辅助调用不纳入本次主模型上下文入口。

## 超参数

Anchor 的全部策略参数定义在 `agent/types/perception/anchor.py` 的 `AnchorConfig`，通过 `RuntimeConfig(perception_config=PerceptionConfig(anchor_config=AnchorConfig(...)))` 注入。Runtime 将同一份配置传给 Perception 和 ModelAnchorBuilder；没有旧字段兼容包装。

| AnchorConfig 字段 | 默认值 | 行为 |
| --- | --- | --- |
| `enabled` | true | 是否使用已有 Anchor 和生成新 Anchor |
| `compression_trigger_tokens` | 400000 | 最近主模型真实 input 达到此值时触发；None 关闭自动触发；也作为准入用量档位的分母 |
| `keep_recent_turns` | 2 | 保持原文的最近完整历史轮次 |
| `output_token_limit` | None | 直接传给 Anchor API 的 max_tokens，不做本地测量 |
| `split_threshold_bytes` | 16384 | 正文与工具调用 JSON 的 UTF-8 字节总数超过此值时，才考虑分段；不是 token 预算 |
| `split_min_turns` | 3 | 分段至少需要的完整轮次数 |
| `max_turns_per_part` | 8 | 分段时每段最多轮数；较近历史分得更细 |
| `max_workers` | 3 | 并发提取任务上限 |
| `max_attempts` | 2 | 整次生成和校验最多尝试次数；失败后保留原文 |
| `retry_output_ratio` | 0.5 | 第 n 次输出上限为初始上限乘以 ratio ** (n-1)，向下取整且至少为 1；未设置输出上限时仍不传上限 |

`PerceptionConfig.output_token_limit` 仍单独控制主模型输出，默认 None。上表内字段全部属于 `PerceptionConfig.anchor_config`；原顶层 `anchor_enabled`、`anchor_output_token_limit`、`keep_recent_turns` 和 `compression_trigger_tokens` 调用方已迁移。Trace 的 `compression_trigger_tokens` 字段保持原名。

原模型窗口/输出预留环境变量及手册/经验 token 预算已删除。`PerceptionMetrics` 只记录构建耗时、真实输入触发依据、准入结果、压缩覆盖、判官耗时和错误等质量指标。

### 准入 AdmissionConfig

进程缺省只覆盖 `mode=shadow`，并用「是否注册了 `memory_read`」覆盖 `readback`。其余用类上的缺省。

| 字段 | 缺省 | 作用 |
| --- | --- | --- |
| `mode` | 类：`off`；进程：`shadow` | 见上文三模式。环境变量 `CONTEXT_ADMISSION_MODE`，只接受 `off` / `shadow` / `active` |
| `min_chars` | 2000 | 短于这个字数的工具结果不值得判 |
| `min_age_turns` | 1 | 之后至少还有这么多个 user，才允许判。1 表示不判当前轮 |
| `edge_chars` | 600 | trim 保留的首尾各多少字 |
| `trim_min_saving` | 200 | 中间至少省这么多字才真正 trim |
| `max_judged` | 24 | 一次构建最多送判多少条，按正文字数从长到短 |
| `readback` | 类：true；进程：有 `memory_read` 才为 true | 占位符是否提示 `memory_read` |
| `judge_weight` | 0.8 | 有判官时：`0.8 * 仍需要的概率 + 0.2 * 相关度` |
| `min_kind_probability` | 0.5 | 类别题概率低于此值时类别保持未知；不猜类别或生成先验分 |

档位必须按 `usage` 严格升序。`defer_below` 不能大于 `trim_below`。缺省三档：

| 用量 ≥ | `defer_below` | `trim_below` | 含义 |
| --- | --- | --- | --- |
| 0.00 | 0.15 | 0.50 | 基础档，无最低用量门槛；很低才移出，中等以下裁剪 |
| 0.30 | 0.25 | 0.60 | 用量达到 30% 后提高裁剪力度 |
| 0.50 | 0.35 | 0.70 | 用量达到 50% 后使用最严档 |

基础档从 0 开始，没有最低用量门槛；每次构建都会判断符合条件的新候选。用量分母仍是 Anchor 压缩阈值：默认 40 万 token 下，30% / 50% 分别对应 12 万 / 20 万 token；达到 40 万且有可压缩前缀时，在 Admission 之后继续执行 Anchor；两者的阈值不同，但执行并不互斥。已有定案用当时的分数对当前最高档重新映射，动作只升不降，不重复调用判官。

准入必须有判官。未配置判官时，本次跳过所有准入投影，包括已有定案的投影，工具原文保留；判官调用异常或任意一批请求失败时也保留本次原文，只记录失败。单条缺少或没有可信的需要度答案时，该条不产生定案，下次构建可重新送判。有可信需要度但类别未知时，仍可按真实需要度判定。

已删除 `prior_weight`、`prior_*` 类别先验和 `judge_head_chars` 摘录配置。旧会话 `source=prior` 或 `source=rule` 的定案不再用于裁剪；判官恢复后重新判断。重复读取、重跑或文件修改也必须交给判官，不再由本地过时规则直接移出。读回钉住的全文继续保留。

`ContextJudgeRequest.result_text` 携带工具消息全文，判官 HTTP state.result 原样发送，不截取开头。调用名和全部参数也完整传入；目标由已有历史中的完整用户消息组成，不再限制最近三条或每条 200 字。首尾裁剪参数只控制判定后交给主模型的投影，不限制判官看到的原文。

### 判官传输

没有 `JEVMODEL_API_KEY` 时不建判官，Admission 本次跳过压缩并保留原文。有密钥时：

| 名字 | 缺省 | 作用 |
| --- | --- | --- |
| `JEV_BASE_URL` | `https://jevmodel.org/v1/systemone` | System One 端点。OpenRouter 同协议的地址写在 `.env.example` |
| `JEV_MODEL` | 端点已知时：jevmodel.org 为 `jev-latest`，OpenRouter 为 `~typesafe/jev-latest`；否则 `jev-latest` | 判官模型名 |
| `JEV_TIMEOUT` | 6 秒 | 单批 HTTP 超时。超时整批失败，本次准入保留原文 |
| `JEV_BATCH_SIZE` | 4 | 每批条数。每条两道题（类别 + 是否还需要），端点一次最多 8 题，所以批大小再大也会被夹到 4 |
| `max_workers` | 4 | 多批时的并发。只有显式传入 `JudgeConfig` 才覆盖；否则用类上的 4 |
| `JudgeConfig.timeout_seconds` / `batch_size` | 6 / 4 | 传入 `RuntimeConfig.judge_config` 时覆盖上面的环境变量 |

判官任意一批失败，本次准入不产生裁剪或移出投影，不取消用户回合。错误信息截断到 300 字，不含密钥和提交的状态。

### 策略配置与协议不变量

相关度词项、长度、签名预览均来自 `AdmissionConfig`。已移除过时结果自动裁剪规则，以及 `path_keys`、`read_markers`、`write_markers`、`stale_rules_enabled` 配置。内存 Trace 窗口来自 `ObservabilityConfig.trace_window`，分类描述、批大小和并发来自 `JudgeConfig`；分段及重试来自 `AnchorConfig`。

System One 每次最多八题、来源短编号只能引用输入、历史工具调用协议不可拆等保持为协议不变量。配置索引见 [流程配置](../../../docs/configuration.md)。

## 落库

组包过程中的投影不写进消息表。落库发生在用户回合结束时的一次 `commit_turn`，和本轮消息、工具调用同一个事务。回合失败也会提交。事务失败则库里仍是上一轮的 Session，内存 Trace 留在 pending。

### `sessions.session_json`

`_upsert_session` 每次提交都重写这一列。`messages` 和 `tool_calls` 不在这列里，它们各有事实表。

和 Perception 有关的字段：

| 字段 | 什么时候写进内存 | 列里有什么 | 为什么要这些字段 |
| --- | --- | --- | --- |
| `context_anchor` | 仅当本次状态是 `created` 或 `extended` | 整份 Anchor v2 | 下一轮 load 要原样校验并复用。`reused`、`not_needed`、`raw_fallback` 不改这列，所以失败的生成不会覆盖上一份合格 Anchor |
| `context_verdicts` | 定案字典有变化时整份替换；读回钉住也算变化 | `message_id → AdmissionVerdict` | 定案跨轮粘住。下次 load 用它重新投影，不必重判，也不能从裁过的正文反推 |
| `summary` | 当前代码不写 | 旧的纯文本摘要 | 只给「没有合格结构化 Anchor」时做生成种子 |

Anchor 各字段的用途：

| 字段 | 为什么有 |
| --- | --- |
| `version` | 固定为 2，用来拒绝旧形状 |
| `anchor_id` | `sha256(session_id : 覆盖末条 message_id : source_digest)` 的前 20 位。同一段原文只会得到同一个 id |
| `session_id` | 防止把别的会话的 Anchor 拿来用 |
| `covered_start_seq` / `covered_end_seq` | 覆盖的是会话 `seq_id` 的闭区间，必须等于这段原文的第一条和最后一条 |
| `covered_start_message_id` / `covered_end_message_id` | 序号会因恢复方式变化时，仍能对上具体消息 |
| `covered_turn_count` | 从最老的 P2 轮次起连续覆盖多少轮。不是任意挑选的轮次 |
| `source_digest` | 覆盖原文的 message_id、seq、正文的 sha256。原文一变，旧 Anchor 失效 |
| `intent` `changes` `decisions` `next_steps` `excluded` | 模型写的事实。分开是为了让「没做成的事」留在 `decisions`，而不是混进 `changes` 被说成已经改完 |
| 事实的 `text` | 一条可独立阅读的原子事实 |
| 事实的 `source_message_ids` | 渲染成 `message:<id>`，供 `memory_read` 读原文。空来源或指向覆盖范围外的 id，整份 Anchor 拒绝 |
| 事实的 `status` | `failed` 专供没成功的工具。渲染时明确告诉模型不能当成已完成修改 |

加载时任一校验失败（会话不符、轮次不连续、不是 user 开头、不全是 P2、摘要不符、id 不符、来源越界），这次构建忽略它。列里的坏载荷要等下一次成功的 `created` / `extended` 才会被换掉。

定案各字段的用途：

| 字段 | 为什么有 |
| --- | --- |
| `message_id` | 字典的键，也是粘住的身份。消息行不改，所以 id 一直有效 |
| `tool_call_id` | 读回引用 `tool:<id>` 对的是工具事实 id，不是消息 id |
| `action` | `keep` / `trim` / `defer`。active 下决定投影；shadow 下只记录会怎么做 |
| `score` | 0 到 1。升级档位时用它重算动作，所以不必再调判官 |
| `source` | 新定案只能是 `judge`；`rule` / `prior` 仅用于读取旧会话，不再复用裁剪 |
| `reason` | 写进占位正文并保存在 Session 定案，供读回反馈使用 |
| `kind` | 判官或工具名给出的类别。没答出类别时为空，下次仍可用先验 |
| `still_needed` | 判官给出的「全文还要不要」概率。先验路径没有这个数 |
| `missed` | 模型读回过被移走的正文。为真之后动作锁在 keep |

钉住只发生在：引用形如 `tool:<id>` 或 `message:<id>`，该定案的消息 id 出现在 Loop 本回合局部集合中（成功的主模型请求实际投影过），且当时动作不是 keep。shadow 的这个列表是空的，所以只记录、不钉。

### `turns.turn_json` 里的 `perception_trace`

Gateway 在提交前从内存 Trace 取出这一回合，放进 `TurnRecord.perception_trace`。没有单独的 perception 表。旧字段名 `precision_trace` 已由迁移 `011` 抄到这个名字。

同时写入两列计数字段，来源是 Trace 里主模型调用的 usage，不是组包估算，也不包括 Anchor 调用：

| 列 | 含义 |
| --- | --- |
| `input_token_count` | 本回合各次主调用的输入 token 之和。任一次没有用量就整列为空 |
| `output_token_count` | 主调用的输出 token 之和。同样，缺一次就为空 |

`perception_trace` 为版本 2，只包含 `version`、`trace_id`、`builds`。每个 build 保存：

| 字段 | 用途 |
| --- | --- |
| `iteration`、`status`、`error` | 构建轮次、成功或失败及错误 |
| `metrics` | 构建耗时、触发依据与阈值、受保护错误遗漏、Anchor 状态/覆盖/尝试/错误、准入候选/判官/规则/投影/误判计数 |
| `calls` | 主模型与 Anchor 的 purpose、attempt、provider、实际 model、耗时、finish_reason、error 和完整 API 原始 usage |

不再保存 messages、tools/schema、逐条 records、正文预览、重复顶层 metrics、投影 ID、P3 空统计、消息数和字符数。聚合指标由每次 build 派生，不重复落库。

`admission_projected_count` 只统计成功主请求中实际投影过的唯一消息，同回合重复投影不重复计数。模型成功读回后，Loop 立即增加当前 build 的 `admission_missed_count`，并将 Session 定案钉为全文；以后构建不重新累计旧的 missed 标记。误判率为同窗口误判数 / 唯一实际投影数，分母为零时为 null。shadow 和失败请求不会增加实际投影数。

前端入口 `/observe/trace?source=trace:perception` 展示质量记录。Details 与 Memory 共用文档式运行笔记和侧边证据样式：正文直接陈列“上下文构建、准入反馈、历史压缩、模型调用与用量”，点击后在同一侧边查看完整指标、调用结果及 API 原始 usage，不叠加弹窗。保留 iteration 切换和刷新；缺失用量显示 `—`，不会推算成零。桌面双栏独立滚动，窄屏以单项详情替换正文，返回恢复滚动和焦点；Escape 先关闭侧边再关闭 Details。列表字段、筛选、查询接口及采集逻辑保持原样。数据库表与 trace 统一在模块观察页，模块、表顺序和字段分组以服务端目录为准。`/tables`、`/traces` 保留跳转。

`024` 移除了历史整包 `turn_json`；`027` 再把构建、模型调用和完整请求上下文合并到 `perception_traces`，迁移前备份并保留全部历史明细。不再提供按版本清空轨迹的脚本。
