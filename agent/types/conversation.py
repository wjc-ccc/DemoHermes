"""
Types - 核心数据结构

Session、Message、MessageAttachment、ToolCall 的字段与 sessions、messages、
message_attachments、tool_calls 的列同名同单位（时间是 UTC 毫秒）。
标 exclude=True 的字段只在一轮内使用，不落库。

    - ContentPart  : 渠道入站的多模态部件，只在构造用户消息时转换一次
    - TurnResult   : Loop → Gateway 的一轮结果
"""
from __future__ import annotations
import json
import time
import uuid
from typing import Any, Dict, Literal
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from agent.types.context import Anchor, AdmissionVerdict
from agent.types.action.execution import ActionExecutionEvidence
from agent.types.memory.mutation import MemoryMutationItem


def now_ms() -> int:
    return int(time.time() * 1000)


#**** Message ****
class ContentPart(BaseModel):  ## 包含字段较为全面  7.13 ✅️
    ## content part basic info -- multimodal ability
    type:Literal["text","image","audio","video","file"] = Field(default="text",description="content type")
    ## text
    text:str = Field(default_factory=str,description="content text")
    ## file
    path:str|None = Field(default=None,description="file path")
    file_name:str|None = Field(default=None,description="attachment file name")
    mime_type:str|None = Field(default=None,description="attachment MIME type")
    size_bytes:int|None = Field(default=None,description="attachment size")
    ## image
    url:str|None = Field(default=None,description="image audio or video path")
    ## other arguments
    data:Dict[str,Any]|None = Field(default=None,description="content data")


class MessageAttachment(BaseModel):
    """message_attachments 的一行；正文只在 Message.content_text。"""
    message_id: str = ""
    ordinal: int = 0
    type: Literal["image", "audio", "video", "file"] = "file"
    path: str | None = None
    file_name: str | None = None
    mime_type: str | None = None
    size_bytes: int | None = None


SourceType = Literal["user_authored", "assistant_authored", "tool_observed", "system_injected",
                     "gateway_generated", "failed_turn_partial"]


class Message(BaseModel):
    """messages 的一行，附件从 message_attachments 装回。"""
    message_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    session_id: str = ""
    turn_id: str | None = None
    seq_id: int = 0
    role: Literal["user", "assistant", "system", "tool"] = "user"
    author_id: str = ""
    status: Literal["completed", "failed"] = "completed"
    source_type: SourceType = "user_authored"
    content_text: str = ""
    created_at: int = Field(default_factory=now_ms)
    iteration: int | None = None
    finish_reason: str | None = None
    # 只给 role=tool：本条回注的工具事实。
    tool_call_id: str | None = None
    attachments: list[MessageAttachment] = Field(default_factory=list)
    # 本轮已进入实际请求的经验卡；提交时写入记忆决策，不落在消息上。
    memory_exposures: list[dict] = Field(default_factory=list, exclude=True)

    @model_validator(mode="before")
    @classmethod
    def _source_from_role(cls, value):
        if isinstance(value, dict) and value.get("source_type") is None:
            value = {**value, "source_type": _ROLE_SOURCE.get(value.get("role", "user"), "system_injected")}
        return value


_ROLE_SOURCE = {"user": "user_authored", "assistant": "assistant_authored", "tool": "tool_observed"}


#**** Tool ****
class ToolCall(BaseModel):
    """tool_calls 的一行。"""
    tool_call_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    session_id: str = ""
    turn_id: str | None = None
    tool_name: str = ""
    status: Literal["pending", "running", "success", "error", "timeout", "cancelled"] = "pending"
    created_at: int = Field(default_factory=now_ms)
    provider_tool_call_id: str | None = None
    readback_reference: str | None = None
    error_text: str | None = None
    effect_state: str | None = None
    finished_at: int = Field(default_factory=now_ms)
    duration_ms: int = Field(default=0, ge=0)
    arguments_json: dict = Field(default_factory=dict)
    result_json: dict | None = None
    pending_mutation: MemoryMutationItem | None = Field(default=None, exclude=True)
    action_evidence: ActionExecutionEvidence | None = Field(default=None, exclude=True)

    @property
    def ok(self) -> bool:
        return self.status == "success"

    @property
    def protocol_id(self) -> str:
        """回注模型时用的调用 id。"""
        return self.provider_tool_call_id or self.tool_call_id

    @property
    def text(self) -> str:
        """回注模型的结果文本，取自 result_json.text。"""
        data = self.result_json if isinstance(self.result_json, dict) else {}
        value = data.get("text")
        return value if isinstance(value, str) else ""

    def protocol_arguments(self) -> str:
        """回注模型的参数文本，使用规范 JSON。"""
        arguments = self.arguments_json if isinstance(self.arguments_json, dict) else {}
        return json.dumps(arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


#**** Session ****
class Session(BaseModel):
    """sessions 的一行；messages、tool_calls、Anchor 和定案从各自的表装回。"""
    session_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    session_key: str = ""
    is_current: bool = True
    scope_key: str = ""
    organization_id: str | None = None
    tenant_id: str | None = None
    user_id: str | None = None
    project_id: str | None = None
    channel: str = ""
    author_id: str = ""
    status: Literal["active", "paused", "completed"] = "active"
    created_at: int = Field(default_factory=now_ms)
    updated_at: int = Field(default_factory=now_ms)
    last_active_at: int = Field(default_factory=now_ms)
    # 最近一次主模型响应的输入 token；压缩阈值只看它。
    last_input_tokens: int | None = None

    messages: list[Message] = Field(default_factory=list)
    tool_calls: list[ToolCall] = Field(default_factory=list)

    @property
    def message_count(self) -> int:
        return len(self.messages)

    def issued_calls(self, message: Message) -> list[ToolCall]:
        """助手消息发起的工具调用：紧跟其后的 tool 消息依次对应。"""
        calls = {call.tool_call_id: call for call in self.tool_calls}
        position = next((i for i, item in enumerate(self.messages) if item.message_id == message.message_id), None)
        issued = []
        for following in self.messages[position + 1:] if position is not None else ():
            if following.role != "tool":
                break
            if following.tool_call_id in calls:
                issued.append(calls[following.tool_call_id])
        return issued

    def assistant_for(self, tool_call_id: str) -> Message | None:
        """发起这次工具调用的助手消息：它后面的 tool 消息依次对应。"""
        previous = None
        for message in self.messages:
            if message.role == "assistant":
                previous = message
            elif message.role == "tool":
                if message.tool_call_id == tool_call_id:
                    return previous
            else:
                previous = None
        return None

    context_anchor:Anchor|dict|None = Field(
        default=None,
        description="Perception v2 结构化 Anchor；覆盖账本由 PerceptionBuilder 校验",
    )
    ### 每个session的message对应的准入定案 这个是上下文准入的逻辑（每个context item是否进入以及进入凭证是什么） 
    context_verdicts: dict[str, AdmissionVerdict] = Field(
        default_factory=dict,
        description="上下文准入定案，按 message_id 索引；只影响发给模型的投影，不改 messages",
    )

    @field_validator("context_anchor", mode="before")
    @classmethod
    def _restore_valid_anchor(cls, value):
        """恢复合法旧字典为 Anchor；损坏载荷保留给 Perception 降级。"""
        if isinstance(value, Anchor) or not isinstance(value, dict):
            return value
        try:
            return Anchor.model_validate(value)
        except (TypeError, ValueError, ValidationError):
            return value

    @field_validator("context_verdicts", mode="before")
    @classmethod
    def _drop_invalid_verdicts(cls, value):
        """损坏的定案按未判处理，不阻断 Session 恢复。"""
        if not isinstance(value, dict):
            return {}
        restored = {}
        for key, verdict in value.items():
            try:
                restored[key] = (
                    verdict
                    if isinstance(verdict, AdmissionVerdict)
                    else AdmissionVerdict.model_validate(verdict)
                )
            except (TypeError, ValueError, ValidationError):
                continue
        return restored

    def add_message(self, msg: "Message") -> "Message":
        """把消息追加进本会话，维护 seq / 计数 / 时间戳。"""
        msg.session_id = self.session_id
        msg.seq_id = len(self.messages)
        self.messages.append(msg)
        now = now_ms()
        self.updated_at = now
        self.last_active_at = now
        return msg


#*** 单个 turn信息统计 ***
class TurnResult(BaseModel):
    """Loop → Gateway：一轮对话结果。"""
    final_text: str | None = None
    session_id: str = Field(default_factory=str)
    turn_id: str = Field(default_factory=str)
    completed: bool = True
    interrupted: bool = False
    error: str | None = None
    persistence_error: str | None = None


class SessionReset(BaseModel):
    closed_session: Session | None
    new_session: Session
