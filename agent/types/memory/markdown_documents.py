"""Markdown document content and filename policy."""
import re
from agent.types.config import PolicyConfig


class MemoryDocumentConfig(PolicyConfig):
    manual_filename: str = "MEMORY.md"
    recommended_headings: tuple[str, ...] = ("个人资料", "沟通与工作偏好", "长期关注")
    credential_value: re.Pattern[str] = re.compile(
        r"(?i)(?:password|passwd|api[_ -]?key|secret|access[_ -]?token|token|密码|密钥|访问令牌)\s*[:=：]\s*\S+"
    )
    api_secret: re.Pattern[str] = re.compile(r"(?i)\bsk-[a-z0-9_-]{8,}\b")
    identity_number: re.Pattern[str] = re.compile(r"\b\d{17}[\dXx]\b")
    invalid_controls: re.Pattern[str] = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
