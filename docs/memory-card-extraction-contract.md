# 卡片提取协议

当前字段、两张核心表和完整链路见 [Memory 最小协议](memory-minimal-contract.md)。模型提示词在 `agent/core/prompt/memoryCardExtraction.py`。

```json
{"cards":[{"kind":"ongoing_fact","source_turn_refs":["T1"],"subject":"Atlas","attribute":"output_dir","content":"Atlas输出到artifacts/reports，仅限本项目。","keywords":["Atlas","输出目录","artifacts/reports"]}],"skipped":[]}
```

更正使用当前请求已展示的 `update_card_ref: C1`；程序复用旧卡 subject、attribute 和槽位并检查目标版本。模型没有自由指定的真实 ID、身份、来源权限、展示字段、累计统计或 metadata。

经验只输出条件、实际动作、观察结果、限制和结果类型；程序生成唯一展示正文。T 编号由程序映射到这次可见的真实用户消息与工具配对。按原始引用回读来源，不复制整段引文。

拒绝原因及失败模型用量进入共享 Trace，任务结果只保留卡片 ID、处理摘要和 Trace 引用。没有第二次 LLM 准入调用。
