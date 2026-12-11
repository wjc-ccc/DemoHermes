# Action

`use_action` 默认开启。命令行 `--use-action` 也是默认开，关闭用 `--no-use-action`。它负责一次工具调用有没有被授权、有没有真正发出、发出之后外部效果落在哪种状态。模型看见什么由 Perception 决定，跨会话记住什么由 Memory 决定，工具自己的 `execute` 仍是业务实现。

Handler 和 Dispatch 始终存在。开关决定它们是否挂上账本、守卫和计划。开启后才导入 Action 实现，并把 `007`–`009` 放进 `RuntimeStorage` 的迁移。关闭时这次打开数据库不跑这三份迁移；库里已经建过的表留着，但没有运行时去写。

## 数据怎么走

一次用户回合的外层顺序：

1. `build_runtime` 先注册工具，再按开关装配 Action。`runtime.start` 在 Gateway 开始接收之前调用 `recover()`。
2. Gateway 进入 `AgentLoop.run_turn`。Loop 在冻结技能之前调用 `ToolHandler.begin_turn`，得到只属于这一轮的 `ToolContext`。（改名对应的逻辑 handler应该freeze对应的上下文snapshot）
3. 每次迭代用这份上下文取工具 schema，交给 Perception 估价，并随模型请求发出。
4. 模型返回工具调用后，Handler 做准入和领取，Dispatch 才调用原来的 `execute`。结果写进内存里的 `session.tool_calls`。
5. 用户回合结束（成功或失败）时，Gateway `commit_turn` 把会话事实和暂存的卡片修改放进同一个事务。提交钩子在这个事务里核对领取凭证。

计划不走渠道入站队列。`Gateway.create_plan` / `run_plan` 存在，HTTP 和 `main` 都没有调用它们。

### 装配时装进什么

`build_action_runtime` 只在 `use_action` 为真时调用，并且发生在记忆工具已经注册之后。

| 部分 | 这一刻做什么 |
| --- | --- |
| `ActionToolCatalog` | 每个已注册工具必须有 `action_policy`，否则装配失败。同时收下 `action_operations`。schema 里的对象被收成 `additionalProperties: false`，远程 `$ref` 直接拒绝 |
| `BuiltinToolAdapter` | 包住原来的 `execute`。记忆工具另外带上卡片库和手册，技能工具带上注册表 |
| `ActionRuntime` | 接上账本、计划库、工件库、闸门、校验器、`PlanRunner`、带账本的 Handler 和 Dispatch |
| 工具集 | 没传 `ActionConfig.toolsets` 时，一个名为 `default` 的集合包含全部已注册工具，`max_risk` 是 `medium`。旁边固定放一个空的 `notify` |
| 提交钩子 | `sessions.attach_action_commit_hook`。Session Store 不导入 Action |

工具集在这里校验一次：工具必须已注册，风险不能高于集合上限，集合不能把单个工具的每轮次数放得比工具自己的声明更宽。风险达到 `high` 且效果不是 `read` 的工具，必须在同一集合里声明一个只读 `recovery_tool`。当前注册表里的工具都是 `low` 或 `medium`，没有声明恢复工具或补偿工具。

`notify` 不暴露任何工具。邮件定时任务把入站 metadata 设成这个名字，Gateway 把它收成 `AssemblyPolicy`。这一轮模型只能回文字。普通定时提示不带这个名字，仍用 `default`。

### 一轮开始冻什么

`create_context` 每轮调用一次，发生在第一次组包之前。

- 工具集来自 `AssemblyPolicy.toolset`，没有就用 `default`。名字不存在就拒绝。配置了 `agent_toolsets` 时，这个 Agent 还必须被允许使用该集合；缺省是空字典，这条不生效。
- `scope_key` 用记忆 scope 的 `storage_key`。没有 scope 时，用渠道、操作者和会话（没有操作者才带上会话）的摘要。
- `actor_id` 用 `memory_scope.user_id`，否则用会话的 `author_id`。`role` 保持默认的 `user`，这一路没有把任何人标成 `owner` 或 `admin`。
- 契约哈希覆盖当前工具集里的每个工具。哈希内容是名字、描述、收紧后的参数 schema、输出 schema、策略、操作级策略、`execute` 的字节码，以及额外 PRE/POST 守卫的字节码。装配时没有注册额外守卫，这两份列表是空的。
- 若这一轮属于计划步骤，先用步骤租约核对计划仍是 `doing`、scope、操作者、Agent 和租约都对得上。然后换成计划创建时冻住的契约，并带上步骤的目标资源和版本。

冻完立刻写入 `action_turns` 和 `action_contracts`。本轮后面的调用都拿这份内存里的哈希做漂移检查，不再重新读工具代码。下一轮用户回合会重新哈希。计划步骤在计划结束前一直用创建计划时的那一份。

`use_skill` 放进契约和观察记录的是本轮冻结正文的 `content_hash`，不是 `skill_versions.revision`。

### 一次调用怎么过

同一批里，`effect=read` 的调用最多 `max_read_workers`（默认 4）个并行。写和外部调用先把已经排队的读排空，再一个一个做。

每个调用：

1. `begin_attempt` 先插入一条尚未准入的尝试。参数原文和解析后的对象不一致，记语法失败。
2. PreGuard 先做一次初步检查，得到生效参数。按生效参数计算幂等键、资源引用和版本，再做一次正式检查。两次的生效参数不一致就拦截。
3. 正式检查看这些事：工具在不在本轮集合里，风险有没有超过集合上限，`permission` 和操作者对不对，参数名不能以 `_` 开头，参数过 schema，当前代码的契约哈希和本轮冻住的一致。`memory_edit` 再查 scope、卡片是否属于这个 scope、是否仍活跃，以及计划和用户来源。写操作如果步骤指定了 `target_ref`，资源必须就是它；非回放时版本也必须仍是 `target_version`。声明了 `precondition_field` 时，参数里的版本必须等于现在的版本，而且本轮或同一计划步骤里已经有这条观察。需要审批时返回 `escalate`，不执行。
4. `ledger.reserve` 在一个写事务里数本轮已准入次数、按幂等键领取、占用资源。没领到发送权就回放、返回暂存提示，或返回 `in_flight` / `unknown`。领到了才进入 Dispatch。
5. Dispatch 用适配器调用 `execute`，超时是工具自己的 `timeout_s`。读超时或异常记 `failed` 并释放占用。写超时或异常记 `unknown`，占用留着。返回后先把外部效果写上账，再跑 PostGuard。POST 失败不能把已经成功的效果改回去，只把 `publish_state` 标成 `blocked`，模型看到的是 `blocked_post`。
6. 读成功后，适配器申报的观察写入 `action_observations`。当前会申报的是：`memory_search` 命中的卡片和修订号，`memory_read` 读到的修订号，`use_skill` 的正文哈希，`memory_edit` 的 `manual_get` 磁盘哈希。文件和命令的结果不进这张表。

幂等键按效果分开：

| 声明 | 键里是什么 | 当前谁在用 |
| --- | --- | --- |
| `read_only` | 每次一个新的随机值 | 所有读工具。不回放 |
| `keyed` | `key_fields` 里的字段 | `memory_edit` 的写操作 |
| `idempotent` | 整份参数 | 当前没有工具这样声明 |
| `non_idempotent` | 这次模型调用的 id | `write_file`、`edit_file`、`bash`、定时任务的增删。同键最多尝试一次 |

同一个键已经 `succeeded`，就重新跑 POST，把当时可发布的结果交回去。卡片修改的回放会去掉 `pending_mutation`，避免再提交一次。同一个键还停在 `prepared` 且就是这一轮，返回「修改已暂存」，不重新执行。`started` 或 `unknown` 不重发。

`deferred_commit` 目前只有 `memory_edit` 的 `card_update` 和 `card_delete`。工具执行成功后，账本停在 `effect_state=started`、`phase=prepared`，卡片修改留在工具调用的 `pending_mutation` 里。手册的替换和恢复没有这个标志，按哈希前置条件当时就写文件。

迟到的超时结果只在租约 token 仍匹配、且状态仍是 `unknown` 时才结算。对不上就只追加一条 `late_result`，不把 `unknown` 改成失败。

资源占用只发生在适配器能标出 `resource_ref` 的写操作上。当前标得出来的是卡片和手册。`write_file`、`edit_file`、`bash` 的资源引用是空的，账本不按路径互斥。文件工具自己用本会话是否完整读过该文件来决定能不能改，这不经过 `action_observations`。

审批、补偿和只读恢复查询的代码都在。当前注册的工具没有一个把 `requires_approval`、`compensation_tool`、`recovery_tool` 或 `effect=external` 打开，也没有任何路径是 `high` 或 `critical`。`approve()` 和 `compensate()` 不是渠道入口，不能从工具参数里带入审批人。

### 提交时结算什么

`commit_turn` 的同一个写事务里，钩子做三件事：

1. `before_commit`：本轮正常完成、未中断、且调用成功的暂存，必须仍是 `prepared`，租约 token、资源占用和过期时间都还在，卡片修订号仍等于领取时看到的版本。对不上就抛 `ActionConflictError`，整次提交一起失败。
2. 卡片修改真正写入后，`record_mutation` 把该账本改成 `succeeded`，`external_ref` 写成 `card:<id>:<revision>`，并释放占用。
3. `finish_turn`：仍停在 `prepared`、且租约还对得上的暂存改成 `failed`。轮次没完成、被中断，或修改最终没写上，都不能留成已落库。

回放出来的证据带 `replayed`，钩子跳过。账本自己在调用期间用短事务先落下去；只有这次暂存的成败跟会话提交绑在一起。

### 启动和计划时补什么

`recover()` 在 `runtime.start` 里先于 Gateway，也在 `run_plan` 开头按该计划的 scope 再跑一次。它只处理效果还是 `started` 或 `unknown`、而且 Dispatch 里已经没有这个条目、租约也已经过期的行。

- `prepared` 过期：标 `failed`，释放占用，事件是 `orphaned_preparation_cancelled`。之后那次 `commit_turn` 会在 `before_commit` 被拒绝。
- 读操作没收尾：标 `failed`。
- 写操作还是 `started`：先标 `unknown`。有 `recovery_tool` 且没超过 `max_recovery_queries` 时，用一个新的 `recovery:` 轮次只调用那个只读工具。当前工具都没声明它，所以停在 `unknown`。
- 恢复查询明确返回成功，才按成功结算。只有 `confirmed_no_effect` 为真，才标失败。查询本身看不见，不能当成没执行过。

计划创建时，`PlanValidator` 检查步骤不空、不重复、依赖无环，目标步骤必须声明 `required_effects`，链段 id 不重复，每段输出 schema 合法。带了 `source_message_id` 时，该消息必须是这个 scope 里的用户消息，而且 `source_type` 不是 `system_injected` 或 `memory_recalled`。新计划的状态必须是 `pending`，步骤必须是 `todo`，不能自带租约或工件。创建时把这些步骤会用到的契约拷进计划。

`run_plan` 每次领取一个依赖都已 `done`、尝试次数还没到上限的步骤，租约默认 5 分钟。步骤没有自己的链时，合成一段 id 为 `result` 的链，提示词就是步骤目标。每一段是一次正常的 Gateway 回合，用户消息 metadata 是 `source_type=system_injected`、`origin=action_plan`。这段因此不能再被拿去当另一个计划的用户授权来源。

一段的输出先落成工件，再过闸门：正文哈希、输出 schema、已注册的语义和事实检查、来源引用。来源只能是已完成的 `turn:`、同 scope 且已成功并可发布的 `ledger:`、或已验收且哈希相符的 `artifact:`。语义和事实检查必须事先 `register`；启动时没有注册任何检查，段上如果写了名字，验收失败。默认段不写这些名字，只查哈希、schema 和来源。

同一段、同一输入哈希已经有 `accepted` 工件时，用当前闸门再验一次，通过就不再调用模型。验收失败且判定是可重试的 `retry` 时，最多再试 `segment_retries` 次（默认 2，加上第一次共 3 次）。这一段里已经有非读效果离开 `not_started`，就不再重试。闸门给出 `repair` 和替换值时，用替换值再落一份工件并再验一次。

步骤收尾看账本，不看模型自己的说法。任一相关效果或补偿仍是 `started` / `unknown`，步骤就是 `unknown`，即使同时还有别的失败。否则，有错误、写失败、发布被拦，或 `required_effects` 里缺一条成功、可发布、且补偿尚未成功的记录，步骤是 `failed`。全部步骤 `done` 计划才是 `done`；中间还有 `unknown`、`doing` 或 `blocked`，计划是 `blocked`。

`apply_patch` 只改失败或阻塞步骤以及依赖它们、且尚未 `done` 的子图。不能改已完成步骤，不能换目标资源或版本，不能把步骤改到计划里没用过的工具集，不能删掉原有的必需效果，不能在还有未对账写操作时改。新增步骤默认最多 8 个。Gateway 没有把补丁暴露成渠道入口。

### 什么时候加载，什么时候更新

| 部分 | 加载 | 更新 |
| --- | --- | --- |
| 迁移 `007`–`009` | 进程打开数据库、且开关为真 | 不随回合变化。关掉开关不会删已有表 |
| 目录、工具集、守卫 | `build_action_runtime` 一次 | 工具代码和 `ActionConfig` 都要下次启动才重新生效。注释写明工具集变更不热更新 |
| 本轮契约和 `ToolContext` | 每轮 `begin_turn` | 本轮不刷新。计划用的是 `create_plan` 时拷下的契约 |
| 尝试、账本、占用、观察 | 每次工具调用的短事务 | 领取、返回、超时、迟到结果、恢复、提交钩子 |
| 审批行 | 只有调用 `approve()` | 追加，不修改旧行。执行时按绑定哈希和过期时间再查 |
| 计划、步骤、补丁 | `create_plan` | 领取、步骤收尾、`apply_patch`。已 `done` 的步骤不能改写 |
| 工件和闸门判定 | 计划段产出时 | 判定更新工件状态。同一输入已验收则复用 |
| 恢复 | 进程 `start`，以及每次 `run_plan` 开头 | 只碰租约已过期且进程内已不在执行的未完成行 |

## 为什么按这个顺序

**先装配目录，再开放请求。** 没声明定级的工具如果留到第一次调用才发现，那一次调用已经没有账本。装配失败比静默放行早。恢复放在 Gateway `start` 之前，是为了不在旧的 `unknown` 还没标出来时就接受新的同类写操作。

**先冻契约，再组包，再执行。** 模型看到的 schema 和 PRE 用来比对的哈希是同一份。执行途中改工具代码，这一轮会因 `contract_drift` 停下，而不是一半用旧参数、一半用新参数。计划把契约放在计划行上，是因为步骤可能跨进程；步骤回合不再采信启动后的新代码。

**先 PRE 和领取，再** `execute`**。** 预算、幂等和资源占用在同一个写事务里决定谁可以发出。发出之后才发现超预算，副作用已经发生。读可以并行，是因为它们不领取资源；同一批里的写先排空读，避免写和读同时看一份正在变的资源。

**先记下外部效果，再决定能不能发布。** POST 看的是输出形状和发布守卫。它拒绝把结果给模型时，磁盘或外部系统上的效果可能已经在了。效果状态和发布状态分开，恢复才不会把「结果没给模型看」收成「动作没发生」。

**卡片修改等** `commit_turn`**，手册修改当时生效。** 卡片还要核验来源消息、修订号和证据，这些检查在会话事务里。暂存停在 `prepared`，进程死在提交前不会被说成已经写上。手册是一份带哈希前置条件的文件，冲突要立刻回到模型，所以不进这个暂存。

**超时的写记** `unknown`**，不记失败，也不释放占用。** 超时只说明调用方不再等待，不说明命令没有改完文件或请求没有到达。同一幂等键因此不能重发。读没有这个外部效果问题，超时直接失败并释放。

**计划的每一段仍是一次普通回合。** 段里的工具走同一套 PRE、账本和提交。段与段之间多出来的是工件和闸门，不是另一套执行器。系统注入的段提示不能反过来当作用户授权，避免计划用自己写下的文字证明自己有权改记忆。

## 为什么不交给别的模块

**Tool 只提供** `execute` **和定级声明。** 风险、幂等、超时和每轮次数写在工具类上，是为了新增工具时不用改 Action 里的工具名表。检查、领取、超时和恢复如果散进每个 `execute`，文件工具和记忆工具会各写一遍，而且关不上。Action 关掉时，同一批工具仍由 `_dispatch_basic` 直接执行。

**AgentLoop 只迭代。** 它建立本轮身份、冻结技能、调用 Perception、把工具结果放进 Session。它不写数据库，也不决定一个键能不能重发。执行上下文放在这一轮的 `ToolTurnContext` 上，不放在共享 Loop 的属性上，避免两个会话串用同一份契约。

**Perception 只决定这一次请求看什么。** 它从已经放进 `session.tool_calls` 的 `action_evidence.effect_state` 知道某个旧调用后来是不是真成功，用来做准入。它不领取、不恢复、不改账本。效果状态是执行时抄上去的；组包不再查 `action_items`。

**Memory 决定记住什么。** 卡片的暂存和证据规则在记忆模块。Action 只在提交事务里核对这张暂存还是不是当时领到的那一份，并写下效果回执。关掉 Action，卡片修改仍随会话事务提交。关掉 Memory，账本继续记文件和命令，只是没有记忆工具。

**Gateway 串行会话并提交事实。** 计划由它在 Loop 外调度，每一段仍调用原来的 `_run_turn`。它不解释 DAG，也不保存步骤租约。没有装配 Action 时，`create_plan` / `run_plan` 直接拒绝，普通对话保持原样。

**Skill 是人写的操作说明。** `skill_versions` 备份文件。Action 观察的是这一轮冻结正文的哈希，用来发现执行时正文已经和组包时不同。技能目录不参与幂等和恢复。

`tool_calls` **是对话事实，不是效果账本。** 它在回合提交时追加，记录模型当时看到的参数和结果，以及一份 `action_evidence`。恢复和跨回合回放要在进程重启后仍能回答「这个键发出去了没有」。这个问题写在 `action_items` 上，因为对话事实可能还没提交，而效果已经发生。

**MCP 不是执行器。** `ToolPolicy.source` 可以写成 `mcp`，目录注释写明这个声明本身不授予执行权。当前没有工具把它设成 `mcp`，也没有 MCP 传输。本进程的工具全部来自 `build_runtime` 里的显式注册。

## 超参数

下面的「进程缺省」是没把 `RuntimeConfig.action_config` 换成另一份 `ActionConfig` 时的值。时间在库里是毫秒整数。工具自己的风险、超时和每轮上限不在 `ActionConfig` 上。

### 开关和运行时 `ActionConfig`

| 字段 | 缺省 | 作用 |
| --- | --- | --- |
| `use_action` | true | 关则不导入实现、不挂账本和钩子、不跑 `007`–`009`。`create_plan` / `run_plan` 拒绝 |
| `default_toolset` | `default` | 回合没指定集合时用它。配置里没有这个名字，装配失败 |
| `toolsets` | 空 | 空则合成一个包含全部已注册工具、`max_risk=medium` 的 `default` |
| `agent_toolsets` | 空 | 非空时，Agent 只能使用名单里的集合 |
| `max_read_workers` | 4 | 一批里读操作的并行度，也是执行线程池的大小 |
| `lease_ms` | 60000 | 写操作领取时长的下限。实际租约是它和 `timeout_s * 1000` 里较大的一个 |
| `plan_lease_ms` | 300000 | 步骤领取时长。过期后下次 `run_plan` 按账本把步骤收成 `ready` 或 `unknown` |
| `patch_cap` | 8 | 一次补丁最多新增几个步骤 |
| `segment_retries` | 2 | 段验收失败后额外重试的次数。第一次加上这些次数 |

`Toolset.max_risk` 缺省 `medium`。`max_calls` 缺省空，空则用工具自己的 `max_calls_per_turn`。集合里的次数必须落在 `1` 到该工具声明值之间，不能放宽。

### 工具策略 `ToolPolicy` 的缺省

没写明的字段用这些值：`source=builtin`，`effect=read`，`risk=low`，`permission=any`，`idempotency=read_only`，`max_calls_per_turn=8`，`max_attempts=3`，`max_recovery_queries=8`，`timeout_s=30`，`requires_approval=false`，`deferred_commit=false`。

`write` / `external` 不能再声明 `read_only`。`keyed` 必须有 `key_fields`。`external` 且 `non_idempotent` 在策略对象上就拒绝，不能留到执行时自动发出。

当前注册表实际写上的差异：

| 工具 | effect | risk | 幂等 | 每轮上限 | 超时 | 其他 |
| --- | --- | --- | --- | --- | --- | --- |
| `calculator` `memory_search` `memory_read` `use_skill` | read | low | 每次新键 | 8 | 30 秒 | |
| `read_file` | read | low | 每次新键 | 64 | 60 秒 | |
| `glob` `grep` | read | low | 每次新键 | 64 | 120 秒 | |
| `write_file` `edit_file` | write | medium | 按调用 id，只许一次 | 64 | 60 秒 | 不占资源引用 |
| `bash` | write | medium | 按调用 id，只许一次 | 64 | 600 秒 | 租约因此是 600 秒 |
| `schedule` 的 `list` | read | low | 每次新键 | 8 | 30 秒 | |
| `schedule` 的 `add` / `remove` | write | low | 按调用 id，只许一次 | 8 | 30 秒 | `permission=user` |
| `memory_edit` 的 `manual_get` | read | low | 每次新键 | 8 | 30 秒 | 成功后记下手册哈希 |
| `memory_edit` 的 `card_update` / `card_delete` | write | medium | 按操作、卡片、期望修订、期望哈希、修订号 | 8 | 30 秒 | `permission=user`，前置字段 `expected_revision`，随回合提交 |
| `memory_edit` 的 `manual_replace` / `manual_restore` | write | medium | 同上 | 8 | 30 秒 | `permission=user`，前置字段 `expected_hash`，当时写文件 |

`when_to_use` 和 `when_not_to_use` 拼进给模型的描述。它们不参与 PRE 的通过与否。

### 策略配置与协议不变量

| 常量 | 值 | 作用 |
| --- | --- | --- |
| 读结果进账本的上限 | JSON 超过 `ToolPolicyConfig.artifact_threshold_chars`（默认 8192 字） | 账本只留 `output_hash`。交给模型的工具结果仍是全文。读操作不回放，所以这条不改变模型下次看到的内容 |
| 风险序 | low < medium < high < critical | 集合上限和恢复工具要求都用这个序 |
| 计划段缺省输出 | `{"type": "string"}` | 步骤没写链时，整段最终文本就是工件正文 |
| 闸门层 | syntax、structure、semantics、facts，另加 pre、post | 语义和事实层只跑段上点名、且已注册的检查 |
| 恢复轮次 id | `recovery:` 加随机值 | 恢复查询不复用原来的计划租约和目标版本 |

## 落库

对话原文在 `sessions`、`messages`、`tool_calls`、`turns`。那是回合提交时写下的事实。`tool_calls.effect_state` 保存 Action 效果状态，Perception 重新加载会话时读这一列。领取、发布和租约仍在账本表；账本表回答的是进程重启之后效果还在不在。

Action 自己的表只在开关开启、迁移跑过之后存在。调用期间的账本用短事务；暂存的最终成败在 `commit_turn` 里。多数表是「少量可查询的列，加一份完整 `payload_json`」。下面列的字段，没说成列的都在 payload 里。

### `action_items`

一个业务动作一行。幂等键唯一。恢复、回放和计划收尾都读它，不重放事件表。

列：`entry_id`、`idempotency_key`、`scope_key`、`tool_name`、`effect_state`、`phase`、`publish_state`、`revision`、`resource_ref`、`lease_expires_at`、`created_at`、`updated_at`、`payload_json`。

| 字段 | 什么时候写 | 为什么留 | 什么时候读 |
| --- | --- | --- | --- |
| `entry_id` | 准备执行时生成。拦截也生成一行 | 尝试、事件、占用、工具事实上的证据都指它 | 回放、提交钩子、恢复 |
| `idempotency_key` | 正式 PRE 通过后按上表的规则计算。拦截行用 `blocked:` 加尝试 id，避免占住业务键 | 同一个写动作不会发出两次 | `reserve` 按它找已有行 |
| `effect_state` | 领取时 `started`；成功 `succeeded`；读失败 `failed`；写超时或异常 `unknown` | 成功之后不能改成失败。`unknown` 禁止重发 | 回放、恢复、计划判断步骤是否可重试 |
| `phase` | 暂存是 `prepared`，做完是 `finished`，PRE 拒绝是 `blocked_pre` | 把「工具返回了但卡片还没跟回合一起提交」单独标出来 | 提交钩子只结算 `prepared` |
| `publish_state` | POST 之后是 `accepted`、`redacted` 或 `blocked` | 效果已经发生，和结果能不能给模型看，是两件事 | 回放；计划的必需效果还要求它是 `accepted` 或 `redacted` |
| `revision` | 插入为 1，每次更新加 1 | 并发更新对不上就拒绝 | `update` 的条件 |
| `resource_ref` `resource_version` | PRE 时由适配器填写。文件和命令通常是空 | 同一 scope 的同一资源同时只许一个写租约；版本用来对前置条件 | 占用表；计划的 `target_ref` |
| `lease_token` `lease_expires_at` `lease_owner` | 领到发送权时 | 迟到结果和提交必须还持有同一张租约 | 恢复跳过未过期的；钩子核对 token |
| `attempt_count` | 每次真正领到发送权加 1 | 不可幂等的动作上限是 1，其他用工具的 `max_attempts` | `reserve` |
| `recovery_count` | 每次发出恢复查询加 1 | 不超过 `max_recovery_queries` | `recover` |
| `requested_args` `effective_args` `input_hash` | PRE 之后 | 同一键如果参数摘要变了，是冲突，不是一次新的执行 | 幂等冲突；恢复查询从生效参数里取恢复工具能接受的字段 |
| `raw_output` `publishable_output` | 工具返回后，以及 POST 之后 | 回放用可发布的那份。长读只留哈希 | 回放和提交时核对暂存内容没被换掉 |
| `pre_decision` `post_decision` | 两次守卫之后 | 拦截原因和审批绑定在里面 | 审批入口从 PRE 证据里取 `approval_binding:` |
| `context` | 领取时抄本轮 `ToolContext` | 恢复时重建 scope、工具集和记忆身份。记忆 scope 对象本身不进 JSON，进的是 `memory_identity` | 恢复、补偿 |
| `compensation_state` | 请求补偿时 `started`，做完后改成结果 | 补偿成功不能再改写。计划把未完成的补偿当成步骤未对账 | `recover` 收尾、计划步骤 |
| `external_ref` | 工具结果里如果有，或者卡片提交后写成 `card:<id>:<revision>` | 恢复和补偿要指回外部对象 | 恢复查询、补偿引用 |
| `contract_hash` `contract_version` | 领取时 | 记下这次是按哪份契约发出的 | 留在 payload 里。漂移检查用的是内存中的本轮哈希，不回读这张表 |

`effect_state` 允许的变化：`not_started` 可以到 `started` 或 `failed`；`started` 可以到 `succeeded`、`failed`、`unknown`；`failed` 可以再被领成 `started`；`unknown` 可以到 `succeeded` 或 `failed`。迟到的暂存还可以把 `unknown` 收成 `started` 且 `phase=prepared`。已经 `succeeded` 的效果不能被后续失败覆盖。卡片暂存在工具返回时仍是 `started`，要等 `commit_turn` 才变成 `succeeded`。

### `action_attempts`

模型的每一次调用一行，在 PRE 之前就插入。所以被拦截的调用也有尝试，只是 `admitted` 仍是 0。

列：`attempt_id`、`entry_id`、`tool_call_id`、`tool_name`、`scope_key`、`turn_id`、`admitted`、`state`、`created_at`、`payload_json`。结束时间和原因在 payload 里。

本轮预算数的是 `admitted=1` 的行，按 scope、回合和工具名。回放和「仍在执行」也会把这次尝试标成已准入，因此占次数。真正发出时 `state` 变成 `started`，结束时改成账本状态。

按计划或步骤列账本时，用尝试的 `turn_id` 去连 `action_turns`，从那一轮的上下文里取出 `plan_id` 和 `step_id`。同一业务动作可以被多次尝试引用。

### `action_events`

每次账本状态变化追加一行：`event_id`、`entry_id`、当时的 `revision`、`event_type`、`created_at`、证据 JSON。

控制流里会出现的类型包括 `created`、`dispatch_intent`、`tool_returned`、`post_decision`、`timeout`、`exception`、`late_result`、`publication_revalidated`、`orphaned_preparation_cancelled`、`orphaned_read`、`recovery_required`、`recovery_query`、`confirmed_no_effect`、`turn_commit_confirmed`、`deferred_cancelled`，以及补偿那几条。

恢复不回放这张表。它只按 `action_items` 的当前状态决定能不能重发。`events()` 能按条目把过程读出来，运行时决策不调用它。

### `action_resource_claims`

主键是 `scope_key` 加 `resource_ref`。一行一个写租约：`entry_id`、`lease_token`。

`reserve` 在领到发送权时写入。另一条未结束的写已经占着同一资源，就返回 `resource_in_flight`。释放发生在读结束、写进入终态、暂存被提交或被取消时。`unknown` 不释放，所以过期之前同一张卡片或同一本手册不会再被写。提交钩子再读一次这张表，确认 token 还是领取时的那一个。

没有 `resource_ref` 的写操作不进这张表。

### `action_observations`

一次成功的读可以写下多行：`scope_key`、`turn_id`、`step_id`、`plan_id`、`resource_ref`、`resource_version`、`attempt_id`。

PRE 的前置条件用它证明：这个版本是本轮或同一计划步骤里刚刚观察过的，不是模型凭空填的 `expected_revision` 或 `expected_hash`。只追加，不更新。失败的读不写。

### `action_approvals`

`approve()` 追加一行：`scope_key`、`tool_name`、`binding_hash`、`actor_id`、`expires_at`。审批人必须非空，过期时间必须在未来。

绑定哈希覆盖工具名、生效参数、scope、操作者、资源版本和本轮契约哈希。PRE 在 `requires_approval` 为真、且没有未过期的匹配行时返回 `escalate`。当前没有工具打开这个标志，Gateway 也不调用 `approve()`。

### `action_turns` 和 `action_contracts`

每轮 `create_context` 各写一次。`action_turns` 的主键是 scope 加 `turn_id`，`context_json` 是那份 `ToolContext`。`action_contracts` 的主键是 scope、回合、工具名，列上有 `contract_hash`，payload 是整份契约。

`action_turns` 被计划过滤使用：从尝试找到这轮上下文，从而知道账本属于哪个步骤。`action_contracts` 当前没有读路径。漂移检查比较的是内存里冻住的哈希和此刻目录算出来的哈希；这张表留下的是当时授权了哪一份契约。

邮件那种空工具集仍会写 `action_turns`，契约行是空的。

### `action_plans`、`action_steps`、`action_patches`

`create_plan` 插入计划和每个步骤。计划 payload 是整份 `Plan`，包括当时拷下的契约和哈希。步骤列上重复放了 `status`、`lease_token`、`lease_expires_at`，方便领取时不用先解析全部 JSON。

| 字段 | 为什么有 |
| --- | --- |
| `plan_id` `scope_key` `actor_id` `agent_id` | 执行和查询都要落在创建时的身份里 |
| `source_message_id` | 非空才表示计划有一条真实用户消息。记忆写操作据此放行 |
| `revision` | 保存和补丁的乐观锁。对不上就拒绝 |
| `status` | 创建时是 `pending`。收尾写成 `done`、`blocked` 或 `failed`。类型里还有 `running`，当前运行器不写它。步骤状态从 `todo` 领到 `doing`，再收成 `done`、`failed`、`unknown` 或 `ready` |
| `depends_on` | DAG。领取时依赖必须都已 `done` |
| `toolset` `required_effects` | 这一步允许的集合，以及哪些工具必须成功且可发布 |
| `target_ref` `target_version` | 写操作必须打在这个资源和版本上。补丁不能改它们 |
| `attempt` `max_attempts` | 步骤领取次数。默认最多 3 次。和工具调用的尝试不是同一个数 |
| `max_iterations` | 盖过 Loop 的迭代上限，只对这一步的回合 |
| `chain` | 空则合成一段 `result` |
| `artifact_refs` | 这一步已经验收的工件 id 和正文哈希。下游按这个读 |
| `contracts` `contract_hashes` | 创建时冻住。步骤回合用它们，不用启动后的新代码 |

`action_patches` 在补丁保存时追加：`patch_id`、`plan_id`、`base_revision`、时间、整份补丁。已完成步骤的内容一旦和旧行不同，保存直接拒绝。

### `action_artifacts` 和 `action_gate_decisions`

每一段模型输出，以及一次 `repair` 的替换值，各插入一行工件：scope、计划、步骤、段、`status`、`content_hash`、`input_hash`、正文和来源引用都在 payload 里。

`input_hash` 覆盖上游工件和这段规格。同一计划步骤、同一段、同一输入哈希的最近一行如果已是 `accepted`，可以跳过模型。`read_accepted` 要求 scope、状态和正文哈希三者都对，下游才能把它当输入。

每次判定追加 `action_gate_decisions`：工件 id、闸门指纹、`verdict`、整份 `GateDecision`。指纹覆盖段规格和已注册检查的版本。判定之后把工件改成 `accepted` 或 `rejected`。旧判定不删，所以同一工件可以留下第一次失败和后来的验收。

### 不在这些表里的东西

文件和命令的正文在工作区，不在账本里。技能正文在 `data/skills` 和 `skill_versions`。卡片正文在记忆表；账本只在提交成功后记下 `card:<id>:<revision>`。模型看到的工具结果全文在 `tool_calls`。Action 不把这些正文复制进自己的表。
