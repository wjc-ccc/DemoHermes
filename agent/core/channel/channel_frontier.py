"""
FrontierChannel — 可视化前端适配器

前端（frontier/）经 HTTP API 与后端交互：
    入站：POST /api/chat 的 JSON body 就是 raw，这里归一化为 InboundEvent
    出站：HTTP 层用 gateway.ask 同步拿回复直接返回；
          deliver_to_OutboundEvent 仅做日志（保持 Channel 契约完整）

raw 约定（dict）：
    {"text": "...", "chat_id": "web", "user_id": "web-user"}
    debug 接口只需要会话来源，直接用 build_source(query)。
"""
from __future__ import annotations

import logging

from .baseChannel import BaseChannel
from agent.types.channel import InboundEvent, OutboundReply, SessionSource

logger = logging.getLogger(__name__)


class FrontierChannel(BaseChannel):
    name = "frontier"

    @staticmethod
    def build_source(raw: dict) -> SessionSource:
        return SessionSource(
            channel=FrontierChannel.name,
            chat_id=str(raw.get("chat_id") or "web"),
            chat_type="dm",
            user_id=str(raw.get("user_id") or "web-user"),
        )

    def parse_to_InboundEvent(self, raw: dict) -> InboundEvent:
        return InboundEvent(
            text=str(raw.get("text", "")).strip(),
            source=self.build_source(raw),
            ephemeral_prompt=self.prompts["dm"],
        )

    def deliver_to_OutboundEvent(self, reply: OutboundReply) -> None:
        # HTTP 同步链路已由 ask() 把回复带回给前端；这里只记账
        error = (reply.metadata or {}).get("error")
        if error:
            self.status["error_count"] += 1
            logger.warning("frontier 出站携带错误: %s", error)
        else:
            logger.info("frontier 出站: %s", reply.text[:self.policy.outbound_preview_chars])

    def start(self) -> None:
        self.status["start"] = True
        self.status["connected"] = True
