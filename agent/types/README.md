# 公开数据契约

agent/types/ 是共享结构、类别、结果和 Protocol 的唯一位置。直接导入具体文件，独立导入全部类型不加载 core、Gateway、Store、Worker 或 SDK。

| 领域 | 内容 |
| --- | --- |
| runtime.py / agent_loop.py | RuntimeConfig、LoopConfig、TurnContext、RuntimeDescription、EnvironmentSnapshot |
| tools.py | ToolCallResult、ToolInvocationContext、ToolTurnContext、ToolDispatchItem、ToolDefinition |
| conversation.py / channel.py | 对话事实与渠道输入输出 |
| context.py / perception/ | Anchor、AnchorConfig（perception/anchor.py）、准入、结果、指标、Trace、Priority |
| memory/ | scope、层级、类别、卡片、快照、提炼、修改、读取、协议及 Trace |
| action/ | 配置、AssemblyPolicy、ToolContext、执行证据、计划、链段和协议 |
| storage.py | Job、归档、AuditEntry、提交回执 |
| skills.py | Skill、冻结选择、草案及可信变更 |
| eval/ | 案例、报告、比较、消融与数据集 |

字段单位和约束维护在定义旁，纯身份、校验与渲染可随数据；IO 与流程留在实现。内部 ContextItem 和 Perception 阶段状态留在 core/perception。类别仅在跨模块共享时进入 types。

直接修改调用方，不提供旧路径包装。Skill 解析在 agent.skills.base，IdentityScope 构建在 core/memory/memory_scope.py。前端 types 表达传输与展示数据。

所有可调超参数、阈值、词表、提示词、工具执行策略和后台调度默认值也在这里定义。配置文件按对应实现模块命名，例如 `memory/extractor.py`、`memory/review_worker.py`、`perception/engine.py`、`bash_tools.py`；`eval/` 内的运行配置与脚本同名。`core` 只加载这些结构，配置结构不导入 `core` 或读取环境变量。

完整配置索引与 JSON / Python 加载示例见 [流程配置](../../docs/configuration.md)。`RuntimeConfig.from_dict()` 是嵌套配置数据的统一加载入口。
