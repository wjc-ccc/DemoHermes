# 持久化字段速查：Memory、Perception Trace、会话执行与 Skill

本文按当前 SQLite 迁移完成后的结构整理，字段依据 agent/core/storage/sqlite/schema、对应 Store 和 agent/types 数据契约。它用于看懂数据库里“存了什么、字段为何存在”，不是旧迁移文件的历史字段清单。

## 阅读约定

- 时间列通常是 UTC Unix 毫秒；例外是 turns.environment_json 内 EnvironmentSnapshot.captured_at，为 Unix 秒。空值表示尚未产生或供应商没有提供，不等于 0。
- *_json 是结构化 JSON。表格列用于索引、关联和快速筛选；JSON 保存对应领域的完整结构或快照。
- 本文只覆盖会话与执行、长期记忆、Memory/Perception trace、Skill；按你的范围不收录 action/audit_events 管理操作记录。
- 只列当前仍使用的表。旧的 traces、trace_items、memory_trace_events、perception_builds、perception_model_calls、model_request_contexts 等是迁移前的结构，不应当作当前表来查。Perception 的旧明细已合并进 perception_traces。

---

## 一、会话与执行

### sessions：会话入口与当前状态

| 字段 | 类型 / 约束 | 存什么、为什么存 |
|---|---|---|
| session_id | TEXT，主键 | 会话实体 ID；供轮次、消息、工具、Anchor 和准入结果引用。 |
| session_key | TEXT | 外部入口的路由键；按它找到用户当前正在使用的会话。 |
| is_current | INTEGER，0/1 | 该会话是否为此入口的当前会话；支持同一入口保留旧会话并启动新会话。 |
| scope_key | TEXT | 记忆与会话数据的身份/项目隔离范围；查询时用它避免跨范围读写。 |
| organization_id | TEXT，可空 | 组织身份的可读组成部分；缺少时可空，隔离主键仍由 scope_key 承担。 |
| tenant_id | TEXT，可空 | 租户身份的可读组成部分。 |
| user_id | TEXT，可空 | 用户身份；用于用户级记忆、Skill 可见性等场景。 |
| project_id | TEXT，可空 | 项目身份；帮助解释 scope 和项目级上下文。 |
| channel | TEXT | 会话来自哪个入口或渠道，例如 CLI、聊天渠道。 |
| author_id | TEXT | 此会话使用的作者/操作者 ID。 |
| status | TEXT | 会话生命周期状态，例如 active、paused、completed。 |
| created_at | INTEGER | 会话创建时间。 |
| updated_at | INTEGER | 最近一次会话信息变更时间。 |
| last_active_at | INTEGER | 最近活动时间；会话列表排序和空闲判断使用。 |
| last_input_tokens | INTEGER，可空 | 最近主模型请求的输入 token 数；帮助判断上下文是否接近压缩阈值。 |

session_key 上有部分唯一索引：同一个入口最多只能有一条 is_current=1 的会话。消息、工具调用、Anchor 和准入结果不塞进 sessions 的 JSON，而是各自独立存储。

### session_anchors：历史压缩 Anchor 的覆盖账本

每个 session_id 最多一行，保存当前 Anchor；下一次更新时整行替换。Anchor 是压缩后的历史摘要，覆盖字段证明它代表了哪些原始消息。

| 字段 | 类型 / 约束 | 存什么、为什么存 |
|---|---|---|
| session_id | TEXT，主键；关联 sessions | 确定这是哪个会话的 Anchor。 |
| anchor_id | TEXT | Anchor 的稳定标识，便于区分和追踪当前摘要。 |
| version | INTEGER，固定为 2 | Anchor 结构版本；读写双方据此解释内容。 |
| covered_start_seq / covered_end_seq | INTEGER | 覆盖的消息顺序范围；用于确认摘要覆盖了哪段历史。 |
| covered_start_message_id / covered_end_message_id | TEXT | 覆盖范围的首尾原消息 ID；比单看序号更容易核验原文。 |
| covered_turn_count | INTEGER | 覆盖轮次数；用来检查 Anchor 的范围是否完整。 |
| source_digest | TEXT | 覆盖来源内容的摘要指纹；检测来源变化或账本不一致。 |
| facts_json | TEXT，JSON | 五个事实槽：intent、changes、decisions、next_steps、excluded。每槽是事实数组；每条事实含 text、source_message_ids、status，保留摘要内容、来源和事项状态。 |

### admission_verdicts：历史工具结果的上下文准入决定

主键为 session_id + message_id。它记录历史工具结果是否原样保留、裁短或延后；决定只影响送给模型的上下文投影，不改写 messages 中的原文。

| 字段 | 类型 / 约束 | 存什么、为什么存 |
|---|---|---|
| session_id | TEXT，主键组成部分；关联 sessions | 决定所属会话。 |
| message_id | TEXT，主键组成部分 | 对应被评估的历史消息；同一会话、同一消息只保留一个当前决定。 |
| tool_call_id | TEXT，默认空串 | 若结果来自工具，关联原始工具调用；空串表示没有工具调用 ID。 |
| action | TEXT | keep、trim 或 defer；表示保留全文、裁短展示或暂不纳入。 |
| score | REAL，0–1 | 准入判断分数；支持解释与调参。 |
| source | TEXT | rule、judge 或 prior；说明决定来自规则、判定器还是恢复的旧决定。 |
| reason | TEXT | 人可读的判定理由。 |
| kind | TEXT，可空 | 被判断内容的类别，便于解释针对什么内容做了决定。 |
| still_needed | REAL，可空 | 判定器估计该内容仍有用的程度；未评估时为空。 |
| missed | INTEGER，0/1 | 标记系统之后发现本应保留/读回的内容是否被漏掉；用于质量指标。 |

### turns：每一轮执行的事实

session_id + sequence_no 唯一确定会话内的一轮。消息和工具结果由 turn_id 单独关联；环境快照保留本轮运行条件。

| 字段 | 类型 / 约束 | 存什么、为什么存 |
|---|---|---|
| turn_id | TEXT，主键 | 本轮 ID；连接消息、工具、感知轨迹和 Memory trace。 |
| session_id | TEXT，关联 sessions | 本轮属于哪个会话。 |
| sequence_no | INTEGER | 会话内轮次顺序；用于顺序回放与历史边界校验。 |
| status | TEXT | completed、interrupted 或 failed；区分正常完成、中断和失败。 |
| started_at / finished_at | INTEGER | 本轮起止时间；用于耗时、顺序和运行诊断。 |
| input_token_count / output_token_count | INTEGER，可空 | 本轮主模型输入、输出 token 用量；供应商没有报告时保持空。 |
| error_text | TEXT，可空 | 完整失败信息，便于直接定位错误，而非只存错误码。 |
| user_message_id | TEXT | 触发本轮的用户消息 ID；供记忆抽取等流程定位事实来源。 |
| memory_pending | INTEGER，0/1 | 本轮是否等待进入长期记忆处理队列；避免漏排或重复安排。 |
| environment_json | TEXT，JSON，可空 | 本轮环境快照：snapshot_id、session_id、turn_id、captured_at、cwd、git、runtime、schema_version。runtime 通常含 model_name、prompt_hash、tool_schema_hash、skill_versions（Skill 名称到正文哈希）；用于对照当时环境，不代表完整可复现模型请求。 |

### messages：会话中的消息原文

文本正文留在 content_text；非文本附件放在 message_attachments。session_id + seq_id 保证一个会话内消息次序唯一。

| 字段 | 类型 / 约束 | 存什么、为什么存 |
|---|---|---|
| message_id | TEXT，主键 | 消息唯一 ID；用作 Anchor、准入决定和长期记忆来源引用。 |
| session_id | TEXT，关联 sessions | 消息属于哪个会话。 |
| turn_id | TEXT，可空，关联 turns | 消息属于哪一轮；历史或特殊系统消息可为空。 |
| seq_id | INTEGER | 会话内消息顺序；工具回复通常紧跟发起它的助手消息。 |
| role | TEXT | user、assistant、system 或 tool；确定消息角色和上下文位置。 |
| author_id | TEXT | 消息作者/操作者标识。 |
| status | TEXT | completed 或 failed；保留消息自身是否正常产生。 |
| source_type | TEXT | 信息来源：user_authored、assistant_authored、tool_observed、system_injected、gateway_generated、failed_turn_partial 等；用于判断原文来源。 |
| content_text | TEXT | 可读正文或工具回注文本；原始对话与证据的主要内容。 |
| created_at | INTEGER | 消息生成时间。 |
| iteration | INTEGER，可空 | 所属模型循环迭代；定位同一轮内第几次模型往返。 |
| finish_reason | TEXT，可空 | 模型响应结束原因；辅助区分正常回答、工具调用和受限结束。 |
| tool_call_id | TEXT，可空 | role=tool 时指向对应的工具事实，令工具消息与 tool_calls 精确配对。 |

### message_attachments：消息中的非文本内容索引

主键为 message_id + ordinal。附件内容本身通常由 path 指向文件；这张表使消息仍能按顺序恢复附件清单。

| 字段 | 类型 / 约束 | 存什么、为什么存 |
|---|---|---|
| message_id | TEXT，主键组成部分；关联 messages | 确定附件属于哪条消息。 |
| ordinal | INTEGER，主键组成部分 | 附件在原消息中的顺序，从 0 开始。 |
| type | TEXT | image、audio、video 或 file；决定如何解释和展示附件。 |
| path | TEXT，可空 | 附件存储路径；无本地文件时可空。 |
| file_name | TEXT，可空 | 原文件名，供查看与恢复。 |
| mime_type | TEXT，可空 | MIME 类型；帮助识别媒体格式。 |
| size_bytes | INTEGER，可空 | 文件大小；用于展示和资源处理。 |

### tool_calls：每次工具请求和执行结果

| 字段 | 类型 / 约束 | 存什么、为什么存 |
|---|---|---|
| tool_call_id | TEXT，主键 | Agent 内部调用 ID；消息和记忆来源引用使用它精确关联。 |
| session_id | TEXT，关联 sessions | 工具调用属于哪个会话。 |
| turn_id | TEXT，可空，关联 turns | 若已绑定轮次，记录这次调用属于哪一轮。 |
| tool_name | TEXT | 工具名称；按工具筛选或解释执行记录。 |
| status | TEXT | pending、running、success、error、timeout、cancelled 等执行状态。 |
| created_at / finished_at | INTEGER | 工具调用开始与结束时间。 |
| provider_tool_call_id | TEXT，可空 | 模型协议返回的调用 ID；用于把模型请求和运行时调用对应起来。 |
| readback_reference | TEXT，可空 | 这次读取指向的消息或卡片等来源，例如 message:<id>、card:<id>。 |
| duration_ms | INTEGER | 实测执行耗时；排查慢工具或失败时使用。 |
| arguments_json | TEXT，JSON | 发给工具的完整结构化参数。 |
| result_json | TEXT，JSON，可空 | 执行结果。text 是回注给模型的正文，其余键给程序读取。 |
| error_text | TEXT，可空 | 失败原因；成功时为空。 |
| effect_state | TEXT，可空 | 若调用有外部效果，记录效果状态，帮助理解执行与生效的区别。 |

### Perception 对应的模型输入快照

turns.environment_json 中有配置和环境摘要；Perception 的真正构建过程与请求正文则在下文的 perception_traces 中。二者用途不同。

---

## 二、长期记忆

### memory_cards：用户长期记忆卡片

当前协议是精简卡片。事实类卡片与经验类卡片共用一行结构；正文和关键词放在 JSON，来源以引用 ID 记录，原始对话仍从 messages/tool_calls 查。

| 字段 | 类型 / 约束 | 存什么、为什么存 |
|---|---|---|
| card_id | TEXT，主键 | 卡片 ID；Memory trace、任务和查询用它关联。 |
| scope_key | TEXT | 卡片所属身份/项目范围；保证检索与修改只发生在正确范围。 |
| kind | TEXT | profile、stable_preference、ongoing_fact 或 reusable_experience；区分画像、偏好、长期事实和可复用经验。 |
| slot_key | TEXT，可空 | 事实的稳定槽位，例如某对象的某属性；用于防止同一范围内同槽位出现多个 active 事实。经验类卡片为空，因为经验不占唯一事实槽。 |
| payload_json | TEXT，JSON | 事实通常含 subject、attribute、content；经验通常含 applicability、action、outcome、limitations、outcome_status，可带 subject。用结构化正文减少含义歧义。 |
| keywords_json | TEXT，JSON | 检索关键词；支持 BM25/文本召回，不依赖把整张表做成任意字段查询。 |
| source_refs_json | TEXT，JSON | 来源数组，每项含 source_type、source_id；来源类型是 message、tool_call 或 manual。只存真实引用，不重复复制来源全文。 |
| status | TEXT | active、disabled、superseded 或 deleted；表达卡片能否参与默认召回及其生命周期。 |
| revision | INTEGER，>=1 | 正文含义版本；内容或归属变化时推进版本，避免旧曝光/评判套到新正文。 |
| updated_at | INTEGER | 最近更新时刻；供列表排序及排查卡片新旧。 |
| used_count | INTEGER | 统计实际注入主模型的使用次数；用于经验卡效果统计。 |
| judge_count | INTEGER | 已完成使用判定的次数；用于区分曝光与已评估曝光。 |
| effective_count | INTEGER | 有执行证据表明建议被落实的次数。 |
| helpful_count | INTEGER | 有正向结果证据的次数。 |
| harmful_count | INTEGER | 有负向结果证据的次数。 |
| embedding_json | TEXT，JSON，可空 | 向量缓存，结构为 model 与 vector；仅为检索加速，正文变化会清除旧向量。 |

使用统计遵守 helpful_count + harmful_count ≤ effective_count ≤ judge_count ≤ used_count。active 的非经验卡由 scope_key + slot_key 做唯一约束，避免同一事实槽位同时有多个有效值。

### memory_jobs：长期记忆后台任务

| 字段 | 类型 / 约束 | 存什么、为什么存 |
|---|---|---|
| job_id | TEXT，主键 | 任务 ID；确定性 ID 用于去重、追踪和关联 Memory run。 |
| scope_key | TEXT | 任务所属的记忆范围；防止后台跨身份处理。 |
| job_type | TEXT | extract 或 reflection；区分从轮次提取卡片与回顾实际曝光。 |
| status | TEXT | pending、running、completed 或 failed；后台任务状态机。 |
| input_json | TEXT，JSON | 固定任务输入，如触发轮次、来源分组、卡片及其版本；保证重试针对同一批输入。 |
| result_json | TEXT，JSON，可空 | 已完成的提取或评判结果；失败/未完成时为空。 |
| attempt_count | INTEGER | 已尝试次数；用于有界重试与诊断。 |
| available_at | INTEGER | 最早允许领取时间；支持退避和调度。 |
| claim_token | TEXT，可空 | 当前领取凭证；隔离过期工作者迟到的提交。 |
| lease_expires_at | INTEGER，可空 | 当前租约到期时间；判断领取是否仍有效。 |
| created_at | INTEGER | 任务创建时间。 |
| completed_at | INTEGER，可空 | 任务完成时间。 |
| last_error | TEXT，可空 | 最近失败原因；用于排查及判断重试。 |

### memory_documents：已加载 Markdown 文档登记

表里记录位置、归属和当前内容指纹；正文在 memory_document_versions。这样可以追踪加载版本而不把登记表变成重复正文仓库。

| 字段 | 类型 / 约束 | 存什么、为什么存 |
|---|---|---|
| document_id | TEXT，主键 | 文档 ID；版本历史与 Memory trace 用它关联。 |
| scope_key | TEXT | 文档所属范围；区分不同用户、项目和租户的同名文档。 |
| user_id | TEXT，可空 | 用户文档所属用户；共享规则类文档可为空。 |
| type | TEXT | 文档类别，例如规则、项目说明或长期事实；决定归属与加载用途。 |
| path | TEXT，可空 | Markdown 文件路径；某些历史登记尚无路径时为空。 |
| content_hash | TEXT | 最近登记的有效正文指纹；检测文件是否变化。 |
| last_loaded_at | INTEGER，可空 | 最近登记加载时间；帮助解释本次上下文使用的文档新旧。 |

(scope_key, type, path) 唯一确定一条文档登记。

### memory_document_versions：Markdown 文档的正文历史

主键为 document_id + revision；每份文档独立递增版本。版本保留完整正文，因此源文件后来修改或删除也不会让历史快照失去内容。

| 字段 | 类型 / 约束 | 存什么、为什么存 |
|---|---|---|
| document_id | TEXT，关联 memory_documents | 这版正文属于哪份登记文档。 |
| revision | INTEGER，>0 | 该文档自己的修订号；标识历史内容。 |
| content | TEXT | 这一版的完整 Markdown 正文；供历史回看或恢复。 |
| content_hash | TEXT | 正文指纹；快速判断两版是否内容相同。 |
| actor | TEXT | 修改者/来源，例如 human、model、system。 |
| reason | TEXT | 产生此版本的原因，例如文件变化、模型修改或恢复。 |
| source_ref | TEXT，可空 | 促成修改的消息或其他证据引用。 |
| created_at | INTEGER | 版本保存时间。 |

---

## 三、Memory Trace：长期记忆实际怎么运行

### memory_traces：真实轮次的 Memory 入口

一条真实轮次最多一行。它将前台 Memory 操作和该轮、会话、身份范围连接起来；不是每一步一个事件的旧式事件表。

| 字段 | 类型 / 约束 | 存什么、为什么存 |
|---|---|---|
| trace_id | TEXT，主键 | Memory 轨迹 ID；通常由 turn_id 确定性生成。 |
| turn_id | TEXT，唯一，关联 turns | 对应真实执行轮次；一个轮次最多有一个 Memory 入口。 |
| session_id | TEXT，关联 sessions | 从哪段会话发生。 |
| scope_key | TEXT | 以哪个身份范围执行；用于核验来源和隔离数据。 |
| started_at / finished_at | INTEGER | 前台 Memory 工作的起止时间。 |
| status | TEXT | 对应轮次的 completed、interrupted 或 failed 状态；用于区分正常、失败或中断。 |

### memory_runs：一项实际 Memory 执行及其步骤

一行是一项操作或一次后台尝试。列保存列表/筛选需要的摘要；run_json 是完整 MemoryRun 载荷，包含当时输入、输出、步骤和错误。不同操作的 inputs/outputs 内容会不同。

| 字段 | 类型 / 约束 | 存什么、为什么存 |
|---|---|---|
| run_id | TEXT，主键 | 一次执行的唯一 ID；重试有自己的 run_id，避免覆盖先前尝试。 |
| scope_key | TEXT | 执行所属身份范围。 |
| name | TEXT | 实际操作名，例如 memory.turn、memory.extract、reflection、embedding；按操作识别轨迹。 |
| started_at / finished_at | INTEGER，可空结束时间 | 执行起止时间；运行中时 finished_at 为空。 |
| status | TEXT | running、succeeded、failed、abandoned 等执行结果。 |
| run_json | TEXT，合法 JSON | 完整 MemoryRun：version、run_id、scope_key、name、started_at、finished_at、status、job_ids、inputs、outputs、steps、error。保留执行当时的业务快照和结果，而不是只保存事件名。 |

run_json.steps 中每一步采用 MemoryStep 结构：

| 步骤字段 | 存什么、为什么存 |
|---|---|
| step_id | 步骤 ID；用来连接父子步骤及实际供应商调用。 |
| name | 实际操作名称，例如检索、注入、提交、provider.request。 |
| parent_step_id | 可空父步骤 ID；重建真实嵌套调用顺序。 |
| started_at / finished_at / duration_ms | 开始、结束和实测耗时；未完成步骤可能缺少结束时间。 |
| status / error | 执行状态和错误；保留失败现场。 |
| inputs / outputs | 这一步实际接收的输入和产生的输出；按操作类型变化，可含来源正文快照、候选、评分、提交前后版本或 API 用量。 |
| source_refs | 该步骤涉及的消息、工具、卡片或文档来源引用。 |
| turn_ids | 与此步骤相关的真实轮次；后台批次可关联多轮。 |

Memory 模型物理调用保存在 provider.request 步骤中：outputs 可包含 call_id、provider、model、attempt、usage、finish_reason；inputs 保存该调用需要的上下文。执行快照是为了在来源之后变化时仍能回看当时实际处理的内容。

### memory_trace_run_links：轮次与执行的真实来源关系

一个 Memory run 可被多个轮次共享；关联表避免复制同一份执行，也避免仅凭时间猜它属于哪个轮次。

| 字段 | 类型 / 约束 | 存什么、为什么存 |
|---|---|---|
| trace_id | TEXT，主键组成部分，关联 memory_traces | 哪个轮次的 Memory trace 关联到此次执行。 |
| run_id | TEXT，主键组成部分，关联 memory_runs | 被关联的实际执行。 |
| source_refs_json | TEXT，合法 JSON | 程序核实的关联来源引用数组，例如 turn:<id>、tool:<id>；解释为什么这个 run 与该轮相连。 |

memory_traces 是轮次入口；memory_runs 是实际工作；memory_trace_run_links 是二者之间经过核实的边。后台任务本身仍由 memory_jobs 记录状态，尝试过程和实际模型调用则由 memory_runs 保存。

---

## 四、Perception Trace：上下文如何被构建与发送

### perception_traces：每轮一行的完整感知轨迹

一条记录对应一个 turn_id。汇总列供列表、筛选和质量统计使用；builds_json 保存每次构建和模型调用摘要；request_contexts_json 保留每次模型尝试实际准备发送的请求上下文。请求可能在轮次提交前发生，所以 turn_id 不依赖 turns 外键；即使提交被中断，也尽量留住请求证据。

| 字段 | 类型 / 约束 | 存什么、为什么存 |
|---|---|---|
| trace_id | TEXT，主键 | 轨迹 ID；当前由 turn_id 作为轨迹身份。 |
| session_id | TEXT，可空 | 请求所属会话；提交前或关联信息尚未回填时可空。 |
| turn_id | TEXT，唯一 | 本轨迹对应的轮次；同一轮次只保留一行。 |
| created_at | INTEGER | 轨迹落库/完成时间；支持按时间排序。 |
| status | TEXT | ok、degraded、failed 或初始 running；快速判断本轮上下文构建质量。 |
| build_count | INTEGER | 本轮实际构建了多少次上下文；多轮工具往返可能触发多次。 |
| build_duration_ms | INTEGER | 各次构建耗时合计；用于发现上下文生成变慢。 |
| trigger_input_tokens | INTEGER，可空 | 构建时观测到的输入 token；解释为何触发压缩或检查上下文规模。 |
| compression_trigger_tokens | INTEGER，可空 | 当时的压缩触发阈值；将观测值与策略门槛对照。 |
| admission_projected_count | INTEGER | 被准入策略评估/投影的候选总量；解释上下文裁剪范围。 |
| protected_error_missing_count | INTEGER | 受保护的错误信息缺失数；衡量重要失败上下文是否被遗漏。 |
| anchor_status | TEXT | Anchor 状态：not_needed、reused、created、extended 或 raw_fallback；说明历史摘要如何处理。 |
| anchor_covered_turns | INTEGER | Anchor 覆盖的历史轮次数。 |
| anchor_builder_attempts | INTEGER | 生成或更新 Anchor 的尝试数；失败时便于定位重试。 |
| anchor_error_code | TEXT，可空 | Anchor 构建失败或降级原因代码。 |
| admission_mode | TEXT | off、shadow 或 active；说明准入策略当时只观察、关闭还是实际生效。 |
| admission_candidates | INTEGER | 进入准入判断的候选数。 |
| admission_judged_count | INTEGER | 实际交给判定器评估的条目数。 |
| admission_judge_failures | INTEGER | 判定器失败次数；与候选数对照可定位降级。 |
| admission_judge_latency_ms | INTEGER | 判定器调用耗时合计。 |
| admission_rule_count | INTEGER | 由规则直接处理的条目数；区别于模型判定。 |
| admission_trimmed_count | INTEGER | 被裁短的条目数。 |
| admission_deferred_count | INTEGER | 被延后/暂不注入的条目数。 |
| admission_missed_count | INTEGER | 后续发现被漏掉并需要读回的次数；用于估算准入误伤。 |
| input_token_count | INTEGER，可空 | 主模型请求输入 token 合计；任一调用用量不可确认时保留未知。 |
| output_token_count | INTEGER，可空 | 主模型响应输出 token 合计；缺失用量不伪造为 0。 |
| cache_hit_rate | REAL，可空 | 主模型输入中的缓存命中比例；无可用用量时为空。 |
| readback_miss_rate | REAL，可空 | admission_missed_count / admission_projected_count；没有候选时为空。 |
| anchor_input_tokens / anchor_output_tokens | INTEGER，可空 | Anchor 辅助模型调用的输入、输出用量；单独列出以便看压缩成本。 |
| builds_json | TEXT，JSON 数组 | 按 iteration 保存逐次构建指标、构建状态、错误和 calls；完整明细见下文。 |
| request_contexts_json | TEXT，JSON 数组 | 按 iteration + purpose + attempt 保存实际模型请求快照；包括状态、时间和 payload。 |

### builds_json：逐次构建与实际模型调用摘要

每个数组元素是一轮 PerceptionBuildSummary，包含：

| 构建内字段 | 存什么、为什么存 |
|---|---|
| iteration | 该轮 Agent 循环迭代号；把构建对应到工具往返前后。 |
| status | built 或 failed；保留构建是否成功。 |
| error_text | 构建错误；失败时定位原因。 |
| build_duration_ms | 此次构建耗时。 |
| trigger_input_tokens / compression_trigger_tokens | 本次构建时的输入用量观测和压缩门槛。 |
| admission_projected_count / protected_error_missing_count | 本次候选规模和重要错误上下文缺失情况。 |
| anchor_status / anchor_covered_turns / anchor_builder_attempts / anchor_error_code | 本次 Anchor 的处理方式、覆盖范围、重试和错误。 |
| admission_mode / admission_candidates / admission_judged_count / admission_judge_failures / admission_judge_latency_ms / admission_rule_count / admission_trimmed_count / admission_deferred_count / admission_missed_count | 本次准入开关、候选、判定、耗时、规则处理、裁剪/延后和遗漏计数。 |
| calls | 此次构建期间的模型调用数组；用于分开看主请求与 Anchor 等辅助调用。 |

calls 的每项是一次实际调用摘要：purpose、attempt、provider、model、duration_ms、finish_reason、error_text、input_token_count、output_token_count、cached_input_tokens。它刻意是测量摘要，不保存完整 messages、工具 schema 或供应商原始 usage；实际请求内容单独保存在 request_contexts_json。

### request_contexts_json：每次模型尝试的输入快照

每个元素的身份是 turn_id + iteration + purpose + attempt。重试会各存一项；failed 的尝试也保留，便于发现请求构造或供应商调用失败。

| 请求内字段 | 存什么、为什么存 |
|---|---|
| turn_id / iteration / purpose / attempt | 请求归属和唯一尝试编号；区分同轮迭代及重试。 |
| provider / model | 当时调用的供应商和模型；解释不同模型的行为与耗时。 |
| started_at / finished_at | 请求起止时间，UTC Unix 毫秒。 |
| status | succeeded 或 failed；说明该次尝试结果。 |
| error_text | 失败原因；成功时通常为空。 |
| format | payload 的协议/格式标记，当前主请求通常是 model_input。 |
| payload | provider 即将发送的请求正文快照，通常含 messages、tools 和请求 options；用于核对模型实际看到了什么，而不是事后重建。 |

请求快照在真正调用 Provider 前采集，凭据不会作为请求上下文内容记录。完整请求正文可能包含对话与工具内容，所以它回答的是“实际输入了什么”；Perception 汇总和 calls 则回答“构建质量、用量和耗时如何”。

---

## 五、Skill：技能文件与版本

### skill_versions：Skill 文件的备份/恢复历史

技能运行时的事实来源是技能目录里的 SKILL.md；数据库表仅在正文变化时追加一个备份版本，供恢复使用。启动扫描不从此表加载技能。

| 字段 | 类型 / 约束 | 存什么、为什么存 |
|---|---|---|
| name | TEXT，主键组成部分 | 技能名；同名技能按 revision 保存历史。 |
| source | TEXT，user 或 system | 技能来源类别；恢复及可见性逻辑据此辨别。 |
| revision | INTEGER，主键组成部分，>=1 | 同一技能递增的备份修订号；定位要恢复的版本。 |
| description | TEXT | 技能简介；单独保存，便于版本浏览。 |
| body | TEXT | 被记录时的完整 SKILL.md 文件文本；恢复时写回文件。 |
| content_hash | TEXT | 完整文件内容指纹；判断文件是否变化并避免重复存相同版本。 |
| created_at | INTEGER | 此备份版本写入时间。 |

每轮的 Skill 正文哈希另可能出现在 turns.environment_json.runtime.skill_versions 中，用来解释当时加载的技能版本。那是技能名到正文哈希的环境快照，不是 skill_versions.revision，也不等同于 skill_versions.content_hash 的整文件哈希。模型实际加载的正文会通过 use_skill 工具结果进入 messages/tool_calls；技能选择和冻结本身不由 skill_versions 表驱动。

---

## 六、把数据顺着读一遍

用户从某个 channel 进入时，session_key 找到当前 sessions 行，scope_key 确定这段数据属于哪个身份范围。每次来回交互形成一个 turns 轮次；具体 user、assistant、system、tool 消息按 seq_id 保存在 messages，图片/文件等非文本内容由 message_attachments 按 ordinal 接回，工具发起参数、执行状态和结果则在 tool_calls。这样对话原文和执行事实能分开查，但仍能通过 turn_id、message_id、tool_call_id 串起来。轮次完成后，environment_json 记录模型、提示词/工具结构指纹、Git 和 Skill 正文哈希，帮助说明当时的运行环境。

每次准备请求模型时，Perception 会把当前会话历史、Anchor 和其他上下文源组装成真实输入。perception_traces 的汇总列适合快速看“构建了几次、是否压缩、准入发生什么、耗时和用量如何”；builds_json 进一步回答每次迭代做了什么、调用了哪个模型；request_contexts_json 则保留实际发出的请求正文和失败尝试。三层分别对应列表概览、单次构建细节和模型实际输入，因此不必把超长请求塞进列表列，也不必依赖事后猜测模型看见的内容。

长期记忆卡片是从会话事实中提炼出来、以后可继续召回的内容；memory_cards 保存当前正文、范围、关键词、来源 ID、版本和使用效果统计，memory_jobs 负责安排提取与曝光反思，Markdown 文档登记/版本表保存规则或手册的路径、指纹和历史正文。Memory 的执行过程则落在 memory_runs：每一项操作和步骤保留当时输入、输出、候选、来源快照、错误及真实模型调用；memory_traces 给真实会话轮次一个入口，memory_trace_run_links 说明哪些执行确实与这个轮次有关。这样可以从卡片来源回到消息，也可以从一轮追到记忆如何读取、筛选、注入或更新。

Skill 与长期记忆的职责不同：SKILL.md 是程序性说明文件，目录文件负责运行时加载；skill_versions 只保留变化版本以供备份/恢复；某轮的正文哈希则进入环境快照，模型调用 use_skill 后的说明正文留在对应工具结果/消息中。整体上，sessions/turns/messages/tool_calls 保存“发生了什么”，Perception 保存“上下文如何变成模型请求”，Memory cards/documents 保存“以后还能复用什么”，Memory Trace 保存“记忆实际如何参与或变化”，Skill 版本与环境快照保存“当时可用的是哪版技能说明”。

