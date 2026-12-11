# 流程参数与规则

可调的策略默认值定义在 `agent/types/`，按实际模块命名。`core` 消费配置对象，负责 IO、算法和生命周期；不再定义 `XxxConfig` 或另存一份策略数字。密钥、模型服务地址、渠道凭据和 HTTP 访问控制继续由环境配置管理。

## 加载方式

Python 装配直接传入对应结构，与 `AnchorConfig` 相同：

```python
from agent.core.runtime import build_runtime
from agent.types.runtime import RuntimeConfig
from agent.types.memory.context_loader import MemoryContextConfig
from agent.types.memory.review_worker import MemoryReviewConfig

runtime = build_runtime(RuntimeConfig(
    memory_context_config=MemoryContextConfig(experience_limit=5),
    memory_review_config=MemoryReviewConfig(lease_seconds=45, poll_interval=1),
))
```

也可以使用 JSON：

```powershell
python main.py --config runtime-config.example.json
python main.py --cli --config runtime-config.example.json
```

文件只需填写覆盖项，未填写的模块和字段采用对应结构的默认值。`RuntimeConfig.from_dict()` 递归加载 dataclass 和 Pydantic 结构，拒绝未知字段、非法阈值、非有限时长等。直接构造 `RuntimeConfig` 时，请传配置对象；字典使用 `from_dict()`。启动参数中显式指定的 `--use-memory` / `--no-use-memory`、`--use-action` / `--no-use-action` 优先于文件。

`runtime-config.example.json` 展示的是覆盖示例，不是另一份默认配置。配置在装配时冻结；修改后重新构建 Runtime。省略 `judge_config` 时保留原有环境变量的判官超时和批大小；显式传入时以结构中的值为准。

## 模块对应关系

下表路径均相对 `agent/types/`。Runtime 字段名与类名对应，完整入口见 `runtime.py`。

| 模块 | 配置结构及定义 | 控制内容 |
| --- | --- | --- |
| 主循环 | `agent_loop.py / LoopConfig` | 迭代上限、模型重试、退避、事件预览 |
| 感知 | `perception/engine.py / PerceptionConfig` | 主模型输出、来源优先级和顺序、错误前缀、Anchor 配置 |
| Anchor | `perception/anchor.py / AnchorConfig` | 压缩触发、近期保留、分段、并发、重试和输出衰减 |
| 上下文准入 | `perception/admission.py / AdmissionConfig` | 开关、分档阈值、裁剪、判官权重、词面规则、陈旧结果判定 |
| 判官 | `perception/judge.py / JudgeConfig` | 超时、批大小、并发、分类描述、错误信息长度 |
| 记忆上下文 | `memory/context_loader.py / MemoryContextConfig` | 目录、文档来源、自动召回数量；没有隐藏的三条上限 |
| 记忆提取 | `memory/extractor.py / MemoryExtractionConfig` | 字符切块、重叠、扫描页和扫描量、相关旧卡数量 |
| 记忆后台 | `memory/review_worker.py / MemoryReviewConfig` | 重试、退避、数据库租约、续租比例、轮询和关闭等待 |
| 记忆调度 | `memory/review_scheduler.py / MemoryScheduleConfig` | 自动调度、攒批轮数、提取和 reflection 空闲时间 |
| 记忆效用 | `memory/experience.py / MemoryExperienceConfig` | 成熟度、未采纳降权、停用阈值、向量请求和重试 |
| 经验评判 | `memory/experience_judge.py / MemoryExperienceJudgeConfig` | 采纳和效果的选项描述、观察判定说明 |
| reflection | `memory/reflection.py / MemoryReflectionConfig` | 目标、证据、历史动作、关键词摘录和判定理由长度 |
| 检索 | `memory/retrieval.py / MemoryRetrievalConfig` | 查询、分页、片段、精确匹配分数、BM25 权重和缓存、分词过滤 |
| 卡片校验 | `memory/validation.py / MemoryValidationConfig` | 卡片长度、关键词数量和长度、敏感内容、主体规则 |
| 来源证据 | `memory/claim_evidence.py / MemoryEvidenceConfig` | 明确陈述、更正、否定、成败和来源匹配的词表与表达式 |
| Markdown | `memory/markdown_documents.py / MemoryDocumentConfig` | 个人手册文件名、建议标题、内容校验规则 |
| 动作执行 | `action/config.py / ActionConfig` | 工具集、并发、租约、计划补丁与链段重试 |
| 工具策略 | `builtin_tools.py / ToolPolicyConfig` | 内置声明、按工具和操作覆盖定级、调用预算、超时和结果工件阈值 |
| 本地文件 | `file_tools.py / FileToolsConfig` | 默认行数、glob 数量、二进制探测、完整阅读前置条件 |
| Shell | `bash_tools.py / BashConfig` | 默认和最大超时、输出与预览长度、关闭等待 |
| 内容搜索 | `grep_tool.py / GrepConfig` | rg 超时、二进制探测、文件类型映射 |
| 计算器 | `calculator_tools.py / CalculatorConfig` | 可用二元、一元运算与函数 |
| 模型 | `model.py / ModelConfig` | SDK 超时与重试、Anthropic 默认输出、结构化调用 thinking 规则 |
| Gateway | `gateway.py / GatewayConfig` | 并发、问答超时、轮询、队列大小、关闭、斜杠命令与提示 |
| 渠道 | `channel.py / ChannelConfig`、`channel_qq.py`、`channel_wechat.py` | 去重、附件线程、提示词、群聊提及、重连、心跳、轮询和文本分段 |
| 媒体 | `media.py / MediaConfig` | 存储根目录、大小、下载超时、文件名长度、图片 MIME |
| 定时任务 | `cron.py / CronConfig` | 用户目录、扫描周期、关闭等待、推送渠道与通知工具集 |
| 邮箱 | `mail.py / MailConfig` | 正文、每次取信数量、检查周期、附件策略 |
| 技能 | `skills.py / SkillsConfig` | 运行时扫描目录 |
| SQLite | `storage.py / StorageConfig` | 数据库文件名、连接等待和存储查询上限 |
| 观测 | `observability.py / ObservabilityConfig` | Trace 窗口、事件队列、SSE 心跳、分页、筛选与审计预览 |
| 提示词 | `prompt.py / PromptConfig` | 主系统、压缩、提取、记忆上下文和经验说明、定时、邮件与静默回复标记 |
| 评测和探针 | `eval/<脚本同名>.py / XxxConfig` | 评测提示词、召回档位、线程、调用预算、超时与 CLI 运行默认值 |

前端运行结构与默认值位于 `frontier/src/types/config.ts`；`frontier/src/config.ts` 从该结构加载。冻结题库的事实、评分版本标识和一次性历史数据仍是数据，不作为可调超参数迁移。

## 配置生效的一致性

- 提取 worker 与数据库领取、续租使用同一份 `MemoryReviewConfig`。
- 提取、显式卡片编辑共享校验策略；工具 schema、提取提示词和最终卡片校验采用相同关键词上限。持久化结构只校验业务形状，不再重新施加固定八词上限。
- 经验召回数量来自 `MemoryContextConfig`，Retriever 和快照不会再截成三条。
- 文件、shell、记忆检索工具的实例 schema 根据实际配置更新。
- Perception 和 Anchor Adapter 共享相同的 Anchor 与提示词配置。环境快照记录实际使用的主系统提示词哈希。
- BM25 实例各自持有配置和缓存；不同 Runtime 的策略互不覆盖。

协议不变量仍保留在实现中：例如 System One 每次八题、HTTP 状态码、微信消息类型、AES 块长、毫秒换算、数据库列和身份隔离。它们不是可调的业务策略，修改这些值会改变外部协议或破坏数据契约。

验证配置改造的行为测试位于 `tests/core/test_runtime_configuration.py`，独立类型导入检查位于 `tests/core/test_type_contracts.py`。
