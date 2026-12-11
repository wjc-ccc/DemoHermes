"""turns 表的一行；字段与列同名同单位（时间是 UTC 毫秒）。"""
from __future__ import annotations
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field

from agent.types.memory.trace import MemoryRun


# 边界：不装载消息正文；本轮的消息、工具调用按 turn_id 从各自的表读取。
# 关联：Gateway 生成 TurnRecord，Scheduler 据 status 决定是否排队。


class TurnRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    turn_id: str
    session_id: str
    sequence_no: int = 0
    status: Literal["completed", "interrupted", "failed"]
    started_at: int
    finished_at: int
    error_text: str | None = None
    input_token_count: int | None = Field(default=None, ge=0)
    output_token_count: int | None = Field(default=None, ge=0)
    memory_pending: bool = False
    user_message_id: str
    memory_run: MemoryRun | None = Field(default=None, exclude=True)
