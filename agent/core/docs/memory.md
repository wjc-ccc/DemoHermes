# Memory 最小协议

当前实现使用两张核心表：`memory_cards` 和 `memory_jobs`。迁移为 `015_memory_minimal`。卡片合并和 LLM 准入复核均已移除；Embedding 仅缓存经验正文的向量。

## 持久化字段

`memory_cards`（16 列）：

```text
id, scope_key, kind, slot_key, payload_json, keywords_json, source_refs_json,
status, revision, updated_at,
used_count, judge_count, effective_count, helpful_count, harmful_count, embedding_json
```

- 事实、画像、偏好正文只有 `subject / attribute / content`。
- 经验正文只有可选 `subject`，以及 `applicability / action / outcome / limitations / outcome_status`。展示文本由结构字段生成。
- `source_refs_json` 只有 `{source_type, source_id}`；来源类型为 `message / tool_call / manual`。原文、角色、发生时间和工具参数从原始记录读取。
- `embedding_json` 只有 `{model, vector}`，未缓存为 NULL。程序修改正文时同时清空缓存。
- `status` 为 `active / disabled / superseded / deleted`。没有额外召回开关、成熟度等级或自由 metadata。
- `revision` 只随正文含义和归属变化递增，并清零统计。补来源、关键词、向量及计数不升正文版本。
- 项目边界及明确时间约束保留在业务正文中。此协议没有单独的有效期字段，也不从消息时间推断失效日期；已明确失效的卡片通过状态停用。

`memory_jobs`（13 列）：

```text
id, scope_key, job_type, status, input_json, result_json, attempt_count, available_at,
claim_token, lease_expires_at, created_at, completed_at, last_error
```

任务类型只有 `extract / reflection`，状态为 `pending / running / completed / failed`。确定性任务 ID 去重，随机领取凭证与租约隔离过期提交，最多 3 次尝试，失败后退避 60 秒。同一身份的提取批次按安排顺序处理；失败终止的批次不阻塞后续批次。

## 提取链路

完整用户轮次包含中间工具调用。每 5 个尚未安排的成功完整轮次排出一个 extract；不足时，最后提交后空闲 60 秒刷新。首轮不立即提取，重置及正常退出刷新余量。排队和清除 `turns.memory_pending` 在同一事务完成。自动模式关闭时只显式刷新。

extract 输入为触发原因和固定 `turn_ids`。模型每个输入分组只调用一次；模型只提类别、业务字段、具体关键词、T 来源短编号和必要的 C 旧卡编号。程序绑定真实消息/工具引用、身份、ID、槽位、版本和状态。

超长来源按 8192 字符切片，重叠最多 128 字符；工具片段保留最多 512 字符的用户上下文。不估算输入 token；相关旧卡最多 8 张。

本地校验检查实际可见来源片段、固定批次及身份、结构、敏感信息和关键数字。不要求模型复述真实 ID 或逐字引文。经验关键词默认允许 1—8 个，上限由 `MemoryValidationConfig.max_keywords` 调整；泛词过滤和去重不增加模型调用。

提交把卡片、平铺的提取决定事件和任务完成结果放在同一事务。完全相同正文补来源；同槽明确更正保留旧卡为 superseded，创建零统计的新卡。陈旧目标版本或早于现有事实的旧来源不能覆盖当前正文。已删除内容不能由旧来源重新恢复。

## 搜索与曝光

卡片和 query 共用 jieba 分词；英文标识符和路径保留，Windows 路径统一分隔符。SQLite 内存 FTS5 计算 BM25，不新增持久化索引表。明确项目优先并约束候选，身份隔离在数据库读取时执行。无匹配返回空。

经验自动召回默认 3 张，由 `MemoryContextConfig.experience_limit` 调整，保留已选卡片的完整正文和限制；不计算或限制本地 token。其余三类卡片按需搜索。disabled 卡可主动检索和读取。

只有成功模型请求中真正出现的经验正文才暂存曝光；搜索摘要、未展示的读回页、失败请求均不计曝光。随轮次提交时创建 reflection；同卡、同版本、同轮、同模型最多一次。任务只保存实际展示正文和首次曝光边界，不复制完整卡片对象。

## 空闲反思与升退

reflection 在该身份连续空闲 180 秒且没有前台执行时处理。证据只使用对应轮次曝光后的真实动作、回答和结果；曝光前动作单列，未来轮次不参与。

JEV 只判断 `adopted=yes/no/unknown`、`effect=helpful/harmful/neutral/unknown`，附真实引用和简短理由。没有局部业务结果时收益保持 unknown；单独的工具 success 不足以奖励卡片。

曝光、已判断、采用、正向、负向分别对应五项计数。完成结果、计数和任务状态原子提交；重复完成不重计，复评重新汇总修正差额，旧正文结果不计入新版本。主模型切换时从反思任务按模型重新汇总，不增加卡片模型列。

```text
maturity = (helpful_count - harmful_count) / (helpful_count + harmful_count + 3)
score = BM25 × (1 + 0.5 × maturity)
```

明确未采用至少 5 次且没有正向结果时乘 0.75。明确正负结果至少 5 次且成熟度不高于 −0.25 时停用。unknown 不作为负反馈。相同分数优先曝光较少的卡。

## 重建与验收

重建前生成 SQLite 一致备份。删除旧卡片附表及旧 jobs，不转换旧卡。原始会话、工具、手册、文档登记、共享 Trace 与历史测评归档保留；旧轮次 `memory_pending=0`，不会自动重提取。含非记忆任务的旧队列拒绝删除。历史测评只读归档 JSON，不送入新的卡片模型。

核心验收在 `tests/memory/test_minimal_memory.py`；提取来源、反思、工具曝光、Embedding 和迁移另有相关回归。真实两短例入口：

```powershell
D:/anaconda/python.exe scripts/check_memory_card_pipeline.py --output data/memory-minimal-smoke-新目录
```

该命令会调用现有 DeepSeek、Embedding、JEV 服务，输出请求、原始结果、实际用量和失败记录；不会访问生产卡库或重跑历史大规模测评。


2026-10-20：Memory Trace 一轮一行，仅展示前台 Markdown 自动加载、经验召回和 Memory 工具操作；点击 Details 后各部分直接陈列，不展示执行树。异步提取、JEV 和 Embedding 留在独立 `memory_jobs` 表及执行查询，不计入 Trace 列表或详情。底层 `memory_runs` 和来源关联保留，历史正文使用执行时快照。迁移 `021` 的备份与业务数据保留规则不变。本次简化不迁移数据、不改变调度、不新增模型调用。详见 `docs/memory-trace.md`。
