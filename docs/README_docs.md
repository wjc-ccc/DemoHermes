# 文档目录

文档按用途阅读，判断当前行为时以代码和“当前架构”文档为准。

## 当前架构

先读 [AgentRuntime 运行架构](runtime-architecture.md)，核对实际装配与请求主线。

1. [模块现状](../agent/core/docs/README.md)：skill、tool、gateway、channel、memory、perception、action、loop、mcp 的现行做法。
2. [架构认知索引](recognitionDocs/README.md)：数据类型；模块说明已迁到上面的目录。
3. [SQLite 与 Memory 存储](sqlite-memory-storage.md)：数据库结构与升级规则。运行路径以 [Memory](../agent/core/docs/memory.md) 为准。
4. [经验卡片反馈与场景合并](memory-card-feedback.md)：单卡成熟度、唯一决策表、异步JEV和可退回的向量近邻合并。
5. [Markdown 文档登记与版本历史](memory-documents.md)：文件位置与类型登记、按文档保存正文版本、旧数据迁移。
6. [数据字段命名](field-naming.md)：数据库、接口与前端表头的英文命名及对象 ID 规则。

## 测评

- [跨会话卡片测评](golden-memory-cards.md)：三十个长短案例、六档实际召回、真实调用账单、卡片覆盖与反馈隔离。

## 历史与过程记录

| 目录 | 用途 |
| --- | --- |
| `aiDocs/` | 带日期的设计方案、实施总结与演进计划；可能含未实现或已替换的方案 |
| `timeDocs/` | 每日计划和进度 |
| `errorDocs/` | 开发中遇到的问题和排查日志 |
| `testDocs/` | 各阶段测试记录 |

修改功能时先核对 `agent/core/runtime.py` 的实际装配和 [模块现状](../agent/core/docs/README.md)。不要把历史方案直接写成生产行为。
