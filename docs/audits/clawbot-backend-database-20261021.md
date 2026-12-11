# 微信 ClawBot 后端与数据库排查（2026-10-21）

## 16:13 的失败链路

微信 iLink `getupdates` 成功 → Channel 归一化 → Gateway 恢复现有会话 → 旧进程查询 `sessions.session_json` → SQLite 报错 → Gateway 生成失败提示 → 微信 `sendmessage` 成功。

`data/logs/runtime.log` 的 16:13:08 记录了 `sqlite3.OperationalError: no such column: session_json`，16:13:09 记录了失败提示发送成功。错误发生在会话加载阶段，这条 `hi` 没有进入模型调用和轮次提交。

后端原进程启动于 2026-10-20 21:48:20，数据库在 2026-10-21 已应用 `024_session_message_turn_columns` 和 `025_model_request_contexts`。迁移 024 删除了整包 JSON 列，但旧进程仍持有重构前的查询。当前源码可以读取新列；重启加载新代码后，状态、会话和数据库观察接口恢复为 HTTP 200。

## 真实历史数据回放发现的提交问题

在迁移前备份的隔离副本上执行迁移，再恢复原微信会话并发送 `hi`，复现了 `AuditConflictError: tool_calls.tool_call_id=... 已存在且内容不同`。回复可以生成，但轮次事务回滚。

原库和副本中有 9 条 `arguments_json` 与重新序列化后的字符串不同，解析后的 JSON 内容完全一致。迁移回填保留了 JSON 的键顺序，而新写入使用排序后的规范 JSON；直接比较数据库字符串把表示差异误判成事实变化。

修复位于 `agent/core/storage/sqlite/execution_store.py` 的 `insert_tool_call`：比较前规范化已有的 `arguments_json` 和 `result_json`。它不改写历史记录；参数、结果或其他事实确实变化时，仍抛出冲突并回滚事务。

新增 `tests/storage/sqlite/test_tool_call_json_roundtrip.py`：覆盖非规范 JSON 的会话重载和下一轮提交，以及参数、结构化结果、结果正文确实变化时的拒绝提交。修复前复现为 1 失败、3 通过；修复后相关专项共 9 项通过。

## 数据库验证

从 `data/agent.pre_024_columns.20261021-132724.db` 创建隔离副本，执行迁移并重复打开验证幂等性：

| 数据 | 迁移前 | 迁移后 | 回放一次 hi 后 |
| --- | ---: | ---: | ---: |
| 会话 | 12 | 12 | 12 |
| 消息 | 317 | 317 | 319 |
| 轮次 | 58 | 58 | 59 |
| 工具事实 | 0 | 108 | 108 |

108 条工具事实由迁移 024 从历史消息回填。12 个会话均可恢复；旧微信会话的 73 条历史消息完整保留；新增轮次状态为 `completed`，无 `persistence_error`；全部历史工具行逐列保持原值。

原运行库与副本的完整性检查均为 `ok`，外键检查均为 0 项错误；运行库现有基础迁移校验和与源码一致。

另用只读连接逐条执行原库 108 条工具事实的幂等提交校验，全部通过，无数据库写入。

副本验证详情：`.pytest_tmp/clawbot-database-audit.json`。

## 运行验证

- 独立本地 Frontier 测试会话：真实模型返回 `OK`，HTTP 200，轮次状态 `completed`，两条消息落库，工具调用数为 0。
- 后端状态、会话、数据库观察接口均为 HTTP 200。
- 前端首页和前端到后端的 `/api/status` 代理均为 HTTP 200。
- 最后一次项目重启后，经前端 `/api/chat` 代理调用真实模型返回 `OK`，新轮次及两条消息提交成功。
- 微信、飞书均已连接，渠道错误计数为 0。
- 前端 Vitest：42 项通过；生产构建通过。
- 最终后端全量测试：937 项通过，耗时 174.50 秒；5 条第三方弃用或序列化警告，无失败。
- 历史微信消息回放使用隔离数据库和确定性模型，没有向微信或飞书用户发送测试消息。

## 复测命令

Windows 下统一父子 Python 进程编码，并使用项目内独立临时目录：

```powershell
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
.\.venv\Scripts\python.exe -m pytest -q --tb=short --basetemp .pytest_tmp/clawbot-check
```

前端：在 `frontier` 目录执行 `npm test` 和 `npm run build`。

本次最终测试的 JUnit 报告路径为 `.pytest_tmp/clawbot-full-final-results.xml`。

后续数据库结构变更应在停服后迁移，再启动当前代码，避免旧进程继续访问已移除字段。
