## 本项目核心为构建 Demo Cursor

自主 Agent 框架，目标复现 Cursor 的 Agent 能力并增强可观测性与持久记忆。

### 当前状态（2026-10-10）

- CLI / HTTP（frontier 前端）双入口；Gateway 双队列调度 + AgentLoop 工具内循环
- Memory 使用有界 `MEMORY.md` 手册、最多三张 BM25 经验卡片和按需 `memory_search` / `memory_read` / `memory_edit` 工具；完成对话每 5 轮或空闲 60 秒异步提取，校验通过直接入库；实际曝光在空闲 180 秒后反思，协议见 [最小记忆协议](docs/memory-minimal-contract.md)。
- 统一持久化入口 `RuntimeStorage.open`，运行库 `data/agent.db` 保留原文、卡片版本、手册版本、作业和 Trace。详见 [SQLite 与 Memory 存储](docs/sqlite-memory-storage.md) 和 [Memory](agent/core/docs/memory.md)。
  会话始终保存到 SQLite，Memory 和 Action 开关不影响对话落库与重启恢复。
- 历史设计方案保留在 `docs/aiDocs/`，其中旧 Hot/Daily/Provider 方案不代表当前生产路径。

架构从 [AgentRuntime 运行架构](docs/runtime-architecture.md) 开始。各模块现行做法见 [agent/core/docs](agent/core/docs/README.md)。

### 项目结构速览

```
DemoCursor/
├── main.py             # 一键启动：默认 HTTP :8000（frontier 后端）；--cli 终端模式
├── frontier/           # 可视化前端
├── agent/              # 核心代码包（小写；import 必须保持 agent）
│   ├── runtime.py      # 装配、生命周期与提交后通知
│   ├── core/           # 内部 Loop、Perception、MemoryBuilder、Handler/Dispatch
│   │   └── action/     # 执行控制：账本、Guard、计划、工件和恢复
│   ├── types/          # 跨模块结构、类别与协议
│   ├── gateway/        # 消息枢纽；会话存储由 Runtime 注入 SQLite
│   ├── storage/sqlite/ # RuntimeStorage 与会话/记忆/Job/Trace Store
│   ├── channel/        # 平台适配（CLI / frontier / 飞书 / 微信 / QQ）
│   ├── model/          # LLM 接入（claude / deepseek）
│   ├── tools/          # 工具注册；Memory 搜索、读取与编辑
│   ├── skills/         # Skill 加载与注册
│   └── prompt/         # 提示词 Python 定义
├── tests/              # pytest 入口；tests/memory/ 为 Memory TDD 测试
├── data/               # 运行时数据（记忆文件、日志）
├── logging/            # 日志工具
├── docs/               # 开发文档 → docs/README_docs.md
```

Skill Evolution 已删除；普通技能选择、加载、管理和通用评测保留。开关组合和维护入口见 Runtime 架构。

流程中的超参数与规则统一在 `agent/types/` 的对应模块配置结构中定义，装配入口为 `RuntimeConfig`。可直接传入配置对象，或用 `python main.py --config runtime-config.example.json` 加载覆盖项；密钥与服务地址仍走 `.env`。模块对应表、加载优先级与使用示例见 [流程配置](docs/configuration.md)。
