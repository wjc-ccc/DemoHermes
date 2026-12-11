# MCP

当前仓库的 `agent/` 没有 MCP 模块。没有服务器、传输、工具发现或调用代码，也没有名为 `*mcp*` 的文件。

仅有的痕迹是 Action 策略类型：`ToolPolicy.source` 的可选字面量包含 `"mcp"`，默认值是 `"builtin"`。`ActionToolCatalog` 的注释写明，MCP 声明本身不授予执行权限。没有任何工具把 `source` 设成 `"mcp"`。

这和 Cursor 自己的 MCP 无关。本项目启动时的工具全部来自 `build_runtime` 里的显式 `register`。
