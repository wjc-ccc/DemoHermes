# 模块现状

流程参数与规则统一定义于 `agent/types/`，对应表和 JSON 加载示例见 [流程配置](../../../docs/configuration.md)。

以当前源码为准。一次请求的主链是：Channel → Gateway → Memory 快照 → AgentLoop → Perception → ToolHandler / ToolDispatch → SQLite。

| 模块 | 文档 | 代码 |
| --- | --- | --- |
| Skill | [skill.md](skill.md) | `agent/core/skills/` |
| Tool | [tool.md](tool.md) | `agent/core/tools/`、`tool_handler.py`、`tool_dispatch.py` |
| Gateway | [gateway.md](gateway.md) | `agent/core/gateway/` |
| Channel | [channel.md](channel.md) | `agent/core/channel/` |
| Mail | [mail.md](mail.md) | `agent/core/mail/` |
| Memory | [memory.md](memory.md) | `agent/core/memory/` |
| Perception | [perception.md](perception.md) | `agent/core/perception/` |
| Action | [action.md](action.md) | `agent/core/action/` |
| AgentLoop | [agent-loop.md](agent-loop.md) | `agent/core/agent_loop.py` |
| MCP | [mcp.md](mcp.md) | 当前没有实现 |
