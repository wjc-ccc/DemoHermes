# OpenCode 最终上下文格式：源码核对与示例

研究日期：2026-10-21。固定源码提交：`4d5965762ec5e0d1a0b14630553fc62b51a11fba`。只研究这个提交中 OpenAI Responses 的普通请求路径，不代表所有模型服务的请求结构。

## 哪些是真实源码，哪些是重建

- `01-upstream-test-request.json`：上游测试对 `prepared.body` 的真实预期值，转成 JSON。没有运行上游测试，也没有调用模型。
- `02-instructions.readable.txt`：基于真实默认系统模板和指令渲染规则生成的可读 instructions。模板取自源码；AGENTS.md 正文、日期、目录和环境值均为演示数据。
- `03-first-request.reconstructed.json`：按上述源码规则重建的第一次请求。工具定义采用上游测试的 read fixture，不能当作生产 read 工具的完整 schema。模型沿用测试 fixture，不是模型推荐。
- `04-after-tool.reconstructed.json`：同一演示在一次 read 调用完成后的请求。README 内容与调用 ID 为虚构；read 输出的行号包装依据生产工具源码。
- `05-compaction-input.reconstructed.json`：本地文本摘要压缩后的 input 消息演示。标签与包装句出自源码，摘要和 recent-context 正文为虚构。原生压缩另有分支。
- `UPSTREAM-LICENSE.txt`：公开源码的 MIT 许可。

这些文件不是抓取某个用户会话的网络流量，不是当前 Codex 会话的内部上下文。

## 实际拼装链路

1. context.ts 选择 agent、工具和指令来源。来源依次组合：Code Mode、MCP、references、skills、discovery、builtins、entries；不存在的来源不会自动变成固定占位文字。
2. history.ts 读取当前有效历史和 InstructionState.initial 指令基线。
3. model-request.ts 的 baseTranscript 将 agent.system 或默认系统模板、initial 指令基线组成 system；把历史转成模型消息。
4. 插件 hook 可以调整 system/messages/tools/options。代码随后构造 LLM.request。
5. open-responses.ts 的 lowerConversation 将 request.system 经 joinText 合并成 instructions，把消息降为 input。
6. 工具定义另存 tools。普通非服务端工具的调用和结果成为 function_call / function_call_output。
7. 后续发生的 system 指令变更，在这条协议路径会按时间顺序转换成 developer 消息。它们不一定都在开头的 instructions 中。
8. 传输层可能使用 WebSocket 续接及增量发送。因此某一帧的 input 不一定等于完整的逻辑上下文。

## 对应源码

- [上下文来源和顺序](https://github.com/anomalyco/opencode/blob/4d5965762ec5e0d1a0b14630553fc62b51a11fba/packages/core/src/session/context.ts)
- [系统模板](https://github.com/anomalyco/opencode/blob/4d5965762ec5e0d1a0b14630553fc62b51a11fba/packages/core/src/session/runner/prompt/system.txt)
- [根据工具渲染模板](https://github.com/anomalyco/opencode/blob/4d5965762ec5e0d1a0b14630553fc62b51a11fba/packages/core/src/session/system-prompt.ts)
- [AGENTS 等文件的文字包装](https://github.com/anomalyco/opencode/blob/4d5965762ec5e0d1a0b14630553fc62b51a11fba/packages/core/src/instruction-discovery.ts)
- [日期和环境包装](https://github.com/anomalyco/opencode/blob/4d5965762ec5e0d1a0b14630553fc62b51a11fba/packages/core/src/instructions/builtins.ts)
- [指令基线与变更](https://github.com/anomalyco/opencode/blob/4d5965762ec5e0d1a0b14630553fc62b51a11fba/packages/core/src/session/instruction-state.ts)
- [上下文拼装与插件 hook](https://github.com/anomalyco/opencode/blob/4d5965762ec5e0d1a0b14630553fc62b51a11fba/packages/core/src/session/model-request.ts)
- [文本附件、工具记录、压缩摘要到模型消息](https://github.com/anomalyco/opencode/blob/4d5965762ec5e0d1a0b14630553fc62b51a11fba/packages/core/src/session/runner/to-llm-message.ts)
- [Responses 消息降级与 instructions](https://github.com/anomalyco/opencode/blob/4d5965762ec5e0d1a0b14630553fc62b51a11fba/packages/ai/src/protocols/open-responses.ts)
- [system 数组的拼接规则](https://github.com/anomalyco/opencode/blob/4d5965762ec5e0d1a0b14630553fc62b51a11fba/packages/ai/src/protocols/shared.ts)
- [真实请求编译测试，139 行起](https://github.com/anomalyco/opencode/blob/4d5965762ec5e0d1a0b14630553fc62b51a11fba/packages/ai/test/provider/openai-responses.test.ts#L139)
- [工具 schema 测试 fixture，338 行起](https://github.com/anomalyco/opencode/blob/4d5965762ec5e0d1a0b14630553fc62b51a11fba/packages/ai/test/provider/openai-responses.test.ts#L338)
- [生产 read 工具的结果包装](https://github.com/anomalyco/opencode/blob/4d5965762ec5e0d1a0b14630553fc62b51a11fba/packages/core/src/tool/plugin/read.ts)
- [会话 WebSocket 传输](https://github.com/anomalyco/opencode/blob/4d5965762ec5e0d1a0b14630553fc62b51a11fba/packages/core/src/session/model-transport.ts)

## 看真实会话时应查看什么

OpenCode 自己的会话存储、内部 LLM.request、编译后的 provider request body 是不同层次。想看最终发送内容，应在 provider 序列化或 session 的 http.request hook 处查看正文；WebSocket 路径则还应查看 experimental.ws.send。不要把 API 密钥和 Authorization 请求头一起保存进样例。

本文与 JSON 仅核对并展示源码规则；未安装或启动 OpenCode，未发送任何付费模型请求。

