# 当前架构认知

模块的现行做法在 [agent/core/docs](../../agent/core/docs/README.md)。这里只保留跨模块的数据类型说明。

| 问题 | 文档 | 实现 |
| --- | --- | --- |
| 数据 | [types](types.md) | agent/types/ |
| 各模块现状 | [模块文档](../../agent/core/docs/README.md) | agent/core/ |

主链：Channel → Gateway → Memory 快照 → Loop → Perception/Model/Handler/Dispatch → Store → Reviewer 通知 → 回复。

当前没有 Skill Evolution，也没有 MCP 加载器。历史方案不能作为生产能力的证据。
