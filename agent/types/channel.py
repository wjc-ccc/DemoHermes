"""channel 数据契约。"""
from __future__ import annotations
from typing import Literal
from pydantic import BaseModel, Field

from agent.types.conversation import ContentPart


#**** Channel ****
class SessionSource(BaseModel):
    """消息从哪来、回哪去。"""
    channel: str = Field(default="cli", description="cli / wechat / feishu / api ...")
    chat_id: str = Field(default="local")
    chat_type: Literal["dm", "group", "thread"] = "dm"
    user_id: str | None = None
    thread_id: str | None = None
    reply_to_message_id: str | None = None
    metadata: dict = Field(default_factory=dict)


#*** message bus 输入 ***
class InboundEvent(BaseModel):
    """Channel → Gateway 唯一入站。平台字段已在 Channel 内映射完成。"""
    text: str = Field(default_factory=str)
    content: list[ContentPart] = Field(default_factory=list)
    source: SessionSource = Field(default_factory=SessionSource)
    ephemeral_prompt: str | None = Field(
        default=None,
        description="仅当次注入 API 的平台说明，不写进 Session.messages",
    )
    metadata: dict = Field(default_factory=dict)


#*** message bus 输出 ***
class OutboundReply(BaseModel):
    """Gateway → Channel 出站。只含发送所需；内部状态留在 Gateway。"""
    text: str = Field(default_factory=str)
    # 出站路由：dispatcher 靠 source.channel 选 Channel.deliver_to_OutboundEvent；
    # 回复哪条平台消息看 source.reply_to_message_id
    source: SessionSource = Field(default_factory=SessionSource)
    metadata: dict = Field(default_factory=dict)


from dataclasses import dataclass
from pydantic import Field, model_validator
from agent.types.config import PolicyConfig, PositiveInt, PositiveFloat
from agent.types.media import MediaConfig
from agent.types.channel_qq import QQConfig
from agent.types.channel_wechat import WechatConfig


class ChannelConfig(PolicyConfig):
    prompts: dict[str, dict[str, str]] = Field(default_factory=lambda: {'feishu': {'dm': '当前通道：飞书私聊。回答简洁即可。', 'group': '当前通道：飞书群聊。回答简洁，不要用过多 Markdown 格式。'}, 'qq': {'dm': '当前通道：QQ 私聊。回答简洁即可。', 'group': '当前通道：QQ 群聊。回答简洁，不要用过多 Markdown 格式。'}, 'wechat': {'dm': '当前通道：微信私聊。回答简洁口语化，不要用 Markdown 格式。', 'group': '当前通道：微信群聊。回答简洁口语化，不要用 Markdown 格式。'}, 'cli': {'dm': '当前通道：本地终端 CLI。回答简洁即可。'}, 'frontier': {'dm': '当前通道：Web 可视化前端。回答可使用 Markdown 格式。'}})
    feishu_require_mention: bool = True
    outbound_preview_chars: PositiveInt = 80
    http_timeout: PositiveFloat = 15.0
    inbound_slots: PositiveInt = 32
    media_workers: PositiveInt = 2
    shutdown_timeout: PositiveFloat = 1.0
    dedup_ttl: PositiveFloat = 300.0
    dedup_size: PositiveInt = 1000
    dedup_eviction_divisor: PositiveInt = 5
    media: MediaConfig = Field(default_factory=MediaConfig)
    qq: QQConfig = Field(default_factory=QQConfig)
    wechat: WechatConfig = Field(default_factory=WechatConfig)
