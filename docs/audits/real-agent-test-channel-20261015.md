# 真实test channel与AgentLoop检查

结论：真实链路中发现了代码问题，不能把先前失败都归因于mock。已修复PowerShell错误状态误报和软触发Anchor的装配遗漏。工具主流程能够运行，但大结果预算、memory提取成本与召回仍有明确限制。

## 测试边界

日期：2026-10-15，时区Asia/Shanghai。使用现有方舟deepseek-v4-flash和现有OpenRouter JEV端点。

只有渠道输入和任务材料是测试数据；实际执行链路为：

`TestChannel.ingest → BaseChannel.parse → Gateway/MessageBus → AgentLoop → Perception → ToolHandler/ToolDispatch → 正式本机工具 → SQLite提交 → MemoryReviewWorker`。

测试项目是独立的Lyra目录，内容包括真实config.json、verify.py及两份日志。没有使用黄金题库的FixtureTool，也未接触正式用户会话库。最终隔离数据库为：

`data/diagnostics/agent-live-20261015-v4/runtime/agent.db`。

数据库保留完整对话、工具事实、Perception与Memory追踪；probe_calls额外保存实际请求、响应及usage，probe_turns保存输入、回答与字面检查，probe_events保存事件。请求头和密钥不落入这些审计表。

实际完成8项任务，另补1轮Anchor修复验证。累计10次渠道入站，9轮完成、1轮小窗口预算失败。该失败及其实际调用保留。后续从同一会话续跑，未重复生成前两轮已成功答案。

## 任务与观察

| 任务 | 真实观察 |
| --- | --- |
| Python环境验证 | read_file读取配置；bash运行verify.py，真实退出码3；Python版本命令成功 |
| 更正并修复 | read_file完整读取后，edit_file修改7→30及approved；重跑verify.py退出码0 |
| 日志分析 | 准确提取0.913，同时说明单seed、仅一次验证、不构成生产批准 |
| 无关日志判断 | 读取Vega归档日志，明确其不能作为Lyra批准证据 |
| 历史读回 | memory_read携带正式tool引用和checkpoint_marker查询，找回日志第63行LYRA-CKPT-47B；原条目钉回全文 |
| 缺失文件检查 | 真实执行PowerShell Get-Item；工具返回退出码1，Agent正确说明预期失败 |
| 历史状态回答 | 保留最新30天、更正已批准、验证已修复和单次验证边界 |
| 新会话记忆 | memory_search找到保留期与中文简洁偏好卡；技术背景主要从历史回复找到 |
| Anchor补测 | 修复装配后，实际1次Anchor调用创建成功，覆盖4轮，再用1次主模型回答 |

这是有指导的小样本集成检查；输入中的部分任务明确指定工具。字面断言只检查必要标记，未转换为准确率。实际回答另作人工阅读，不代表大规模自主任务成功率。

## 真实工具

共14次工具调用：read_file 5、bash 4、edit_file 1、memory_read 1、memory_search 3。JSON Schema参数校验全部通过，主模型实际请求中的工具调用与工具结果协议配对全部通过。

其中12次成功，2次返回失败。两次失败均由任务预设：初始保留期不满足verify.py，以及读取明确不存在的文件。未发现其他意外的工具返回失败。另有1次上下文组装失败，不能混入工具执行错误率。

PowerShell真实缺陷已修复：原包装脚本只读LASTEXITCODE，PowerShell cmdlet失败时可能仍返回0，导致ok=True。现在先采集$?，同时保留原生进程的非零退出码。修复前真实负例失败，修复后本机工具8项回归通过。

## JEV

原.env仍为shadow。本测试仅在隔离Runtime使用active；没有改正式.env。

实际发送2次JEV请求，均返回完整判定且usage已保存，两个工具结果都被识别为log：

| 对象 | 仍需全文概率 | 相关度 | 加权分 | 实际动作 |
| --- | ---: | ---: | ---: | --- |
| Lyra训练日志 | 0.33 | 1.00 | 0.464 | 最初trim；随后真实读回，missed=true并钉回keep |
| Vega归档日志 | 0.25 | 约0.143 | 0.2286 | defer |

分数为0.8×需要度+0.2×相关度；动作还受当前压力档位及读回钉住规则影响。keep在这里来自读回保护，不是第三次判官请求。正确答案能通过读回恢复，并不代表压缩完全没有遗漏。

## Anchor

发现的正式Runtime装配问题：软触发compression_trigger_tokens启用、anchor_output_token_limit=None时，ModelAnchorBuilder要求provider_max_output_tokens；原Runtime没有传入，导致模型调用前即失败，回退原文。

已增加PerceptionConfig.anchor_provider_output_limit，默认4096，并由Runtime传入ModelAnchorBuilder。这是模型实际输出预算，独立于Anchor的语义压缩目标；可单独调整。

相关离线回归共58项通过：真实本机工具8项，Runtime/Anchor/软触发41项，配置和类型契约9项。PowerShell负例和Runtime输出预算遗漏均先复现失败，再验证修复。

修复后的实际补测：1次模型调用创建Anchor，覆盖4轮、19条被覆盖上下文记录；来源ID均在可见覆盖范围内，旧原文保持不变。后续回答保留30天更正、验证修复与单次训练边界。新建Anchor在另一份数据库快照中追加，未覆盖前面的失败。

也发现一个语义问题：Anchor和最终回答将verify.py失败部分归因为“配置未批准”，但实际脚本只判断retention_days是否等于30。批准状态的故障因果没有证据。结构和来源ID校验不能保证每个推断都正确。

## Memory

后台实际产生6张卡：profile 1、stable_preference 2、ongoing_fact 2、reusable_experience 1。身份、中文简洁、改前先验证、项目目录及30天更正均有对应卡片。

新会话的“Lyra 保留期”命中了30天卡，“回答偏好”命中了中文简洁卡。查询“技术背景”并指定profile时，没有命中对应profile卡；模型借历史回复答出Python/Agent背景。因此不能宣称profile卡召回成功，原文检索也不能计为卡片命中。

单次verify.py失败被保存为经验卡，带有“只验证一次；未确定具体原因”的边界。卡片内容有真实证据，但普通失败流水是否值得长期保存仍值得审查，本例不足以给出卡片Precision/F1。

累计20次真实memory提取/准入调用。长日志进入分块审查，调用数明显增多；后续3个作业因本测试每阶段16次memory调用上限终止。日志记录的probe_call_budget_exceeded是测试主动拦截，未发送新的HTTP请求，不能归因为API执行故障。已经完成并提交的2个作业和6张卡保留；不能声称后续全部来源已提取完成。

## 预算边界与成本

第一次显式使用32768上下文预算，较长日志返回约1.45万字符，下一次组装触发context_budget_exceeded。read_file成功读取，问题在当前回合工具结果未形成完整的预算分页约束；JEV和Anchor只处理可压缩的历史，不能解决所有当前回合超大结果。后续提高测试窗口到98304继续验证，此项预算问题未由扩大窗口修复。

测试开启45000的软触发；Anchor单独补测关闭JEV及后台Memory、保留最近1轮。这些都是测试实例配置，不能把这轮当作同配置四组消融。tokens_used与anchor_tokens来自生产保守估算器，不等于下表的真实模型token；不据此报告实际节省率。

| 用途 | 真实请求次数 | 实际输入token | 实际输出token |
| --- | ---: | ---: | ---: |
| 主模型 | 19 | 156,892 | 3,067 |
| Memory提取/准入 | 20 | 63,697 | 10,477 |
| JEV | 2 | 2,103 | 156 |
| Anchor | 1 | 8,932 | 844 |
| 合计 | 42 | 231,624 | 14,544 |

实际合计246,168 token，42次实际HTTP请求均有usage。测试上限拦截和Anchor修复前的本地装配失败没有发生模型请求，原始追踪中的缺失usage仍保留为空。没有另付费调用裁判。

## 复用命令

新任务必须用新的output目录，脚本拒绝覆盖已有运行数据：

```powershell
python scripts/probe_real_agent.py --offline-tools --output data/diagnostics/new-tool-check
python scripts/probe_real_agent.py --live --output data/diagnostics/new-agent-check --context-tokens 98304
```

只读汇总已保存结果，不调用模型：

```powershell
python scripts/summarize_real_agent.py --directory data/diagnostics/agent-live-20261015-v4
```

逐次数据与完整审计：data/diagnostics/agent-live-20261015-v4/audit.json。
