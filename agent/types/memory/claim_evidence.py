"""Evidence matching policy, shared across extraction, explicit edits and reflection."""
from __future__ import annotations
import re
from agent.types.config import PolicyConfig


class MemoryEvidenceConfig(PolicyConfig):
    latin_terms: re.Pattern[str] = re.compile(r"[a-z0-9_./+#-]{3,}", re.IGNORECASE)
    han_terms: re.Pattern[str] = re.compile(r"[\u3400-\u9fff]{2,}")
    claim_anchors: re.Pattern[str] = re.compile(r"\b[A-Z][A-Za-z0-9_.-]{2,}\b")
    numeric_anchors: re.Pattern[str] = re.compile(r"\d+(?:\.\d+)*")
    generic_terms: frozenset[str] = frozenset({"用户", "助手", "项目", "事情", "问题", "经验", "信息",
                      "内容", "使用", "记住", "以后", "回答", "偏好"})
    negated_success: re.Pattern[str] = re.compile(
        r"(?:尚未|仍未|未能|没有|并未|尚无|并无|无法|没能|未|不)"
        r"(?:找到|获得|取得|实现|达到|验证|确认|证明|证实|真正|完全|全部|任何|可以|能够|能|曾|有|一定|算作|算是){0,4}(?:成功|通过)"
        r"|\b(?:not|never|no)\s+(?:(?:yet|been|a|any)\s+)*"
        r"(?:success(?:ful|fully)?|passed|succeeded)\b", re.I,
    )
    positive_outcome: re.Pattern[str] = re.compile(r"成功|通过|\b(?:success(?:ful|fully)?|passed|succeeded)\b", re.I)
    negative_outcome: re.Pattern[str] = re.compile(r"失败|报错|\b(?:failed|failure|error)\b", re.I)
    explicit_openings: dict[str, tuple[str, ...]] = {
        "profile": ("我叫", "我是", "我的名字", "我会", "我擅长"),
        "stable_preference": ("以后", "请用", "我喜欢", "我偏好", "我习惯", "不要", "改成"),
        "ongoing_fact": ("我正在", "我目前", "我的项目", "我在做", "我们正在"),
    }
    explicit_requests: tuple[str, ...] = ("记住", "更正", "纠正", "我改主意", "改成", "改为", "以后",
                          "不要再", "忘掉", "忘记", "删除", "删掉", "我使用")
    generic_outcomes: frozenset[str] = frozenset(("success", "succeeded", "completed", "done", "ok", "true", "成功", "完成", "执行成功", "工具执行成功"))
    attribution_exclusion_pattern: str = '(?:不能|不要)(?:把.{0,16})?(?:当(?:作|成)?|算(?:作|成)?|视为).{0,8}我(?:的|本人)|(?:这|那|它|他|她|并|不).{0,6}不是我的(?:职业|偏好|口味|身份)'
    personal_statement_pattern: str = '我(?:本人)?(?:叫|是|喜欢|偏好|习惯|擅长|不喜欢|不爱|讨厌)'
    clause_separator_pattern: str = '[，,。；;！？!?\\n]'
    unconfirmed_capability_pattern: str = '是否|能否|(?:还|尚|仍)?(?:没有|未)验证|不确定'
    preference_pattern: str = '喜欢|偏好|习惯|希望|倾向|prefer|would like'
    event_pattern: str = r"(?:例会|会议|内部讨论|讨论会|周报)"
    fixed_event_pattern: str = r".{0,30}固定|固定.{0,30}"
    recurrence_pattern: str = '周[一二三四五六日天]|星期[一二三四五六日天]|每天|每月|每年|每周'
