"""
消息构建函数 — 全项目统一的 Message 组装入口

    build_user_message      : InboundEvent → role=user
    build_assistant_message : 模型文本 → role=assistant
    build_tool_message      : 工具执行记录 → role=tool（回注上下文用）
"""
from __future__ import annotations
import uuid

from agent.types.conversation import Message, MessageAttachment, ToolCall
from agent.types.channel import InboundEvent
from agent.types.model import ToolCallRequest


def build_user_message(event: InboundEvent) -> Message:
    """入站事件 → 用户消息。channel_prompt 是 ephemeral，不写进消息。附件只留非文本部件。"""
    parts = list(event.content)
    descriptions = []
    for part in parts:
        if part.type == "image":
            descriptions.append(f"[图片附件: {part.file_name or 'image'}；内容未解析]")
        elif part.type == "file":
            descriptions.append(
                f"[文件附件: {part.file_name or 'file'}，类型 {part.mime_type or '未知'}，"
                f"大小 {part.size_bytes if part.size_bytes is not None else '未知'} 字节；正文未解析]"
            )
    content_text = "\n".join([item for item in [event.text, *descriptions] if item])
    return Message(
        role="user",
        content_text=content_text,
        author_id=event.source.user_id or "",
        attachments=[
            MessageAttachment(type=part.type, path=part.path, file_name=part.file_name,
                              mime_type=part.mime_type, size_bytes=part.size_bytes)
            for part in parts if part.type != "text"
        ],
    )


def build_assistant_message(
    text: str,
    tool_call_requests: list[ToolCallRequest] | None = None,
) -> Message:
    """模型输出 → 助手消息。协议里的工具调用在 ToolCall 上，不写进这条消息。"""
    if tool_call_requests:
        seen = set()
        for req in tool_call_requests:
            if not req.id or req.id in seen:
                req.id = uuid.uuid4().hex
            seen.add(req.id)
    return Message(role="assistant", content_text=text or "")


def build_tool_message(record: ToolCall, *, config=None) -> Message:
    """工具执行记录 → role=tool。协议 id 从对应的 ToolCall 取，这里只记事实 id。"""
    from agent.types.perception.engine import PerceptionConfig
    config = config or PerceptionConfig()
    text = record.text if record.ok else f"{config.tool_fail_prefix}: {record.error_text}"
    return Message(role="tool", content_text=text or "", tool_call_id=record.tool_call_id, turn_id=record.turn_id)
