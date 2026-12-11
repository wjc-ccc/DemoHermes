"""两类后台任务的最小领取与提交协议。"""
from dataclasses import dataclass


@dataclass(frozen=True)
class MemoryJobItem:
    job_id: str
    scope_key: str
    job_type: str
    status: str
    input: dict
    result: dict | None
    attempt_count: int
    available_at: int
    claim_token: str | None
    lease_expires_at: int | None
    created_at: int
    completed_at: int | None
    last_error: str | None
