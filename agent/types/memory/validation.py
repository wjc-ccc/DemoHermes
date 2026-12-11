"""Card length, keyword, subject and sensitive-content policies."""
import re
from agent.types.memory.categories import UserCardKind
from agent.types.config import PolicyConfig, PositiveInt


class MemoryValidationConfig(PolicyConfig):
    experience_chars: PositiveInt = 900
    fact_chars: PositiveInt = 500
    max_keywords: PositiveInt = 8
    keyword_chars: PositiveInt = 64
    sensitive_patterns: tuple[re.Pattern[str], ...] = (
        re.compile(r"(?i)\b(?:password|passwd|api[_ -]?key|secret|token)\b"),
        re.compile(r"(?i)\bsk-[a-z0-9_-]{8,}\b"),
        re.compile(r"\b\d{17}[\dXx]\b"),
        re.compile(r"(?:密码|密钥|身份证号|访问令牌)"),
    )
    card_subjects: dict[UserCardKind, tuple[str, ...]] = {
        UserCardKind.PROFILE: ("user",),
        UserCardKind.STABLE_PREFERENCE: ("user", "assistant"),
    }
    generic_keywords: frozenset[str] = frozenset(
        {
            "工作",
            "问题",
            "帮助",
            "事情",
            "任务",
            "经验",
            "项目",
            "用户",
            "助手",
            "work",
            "problem",
            "help",
            "task",
            "experience",
            "project",
            "user",
            "assistant",
        }
    )
