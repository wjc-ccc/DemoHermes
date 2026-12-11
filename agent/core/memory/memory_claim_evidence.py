"""卡片主张与引用原文的轻量一致性检查。

职责：复用词语重合和名称、数字锚点校验。
边界：这是保守过滤，不证明自然语言语义蕴含；来源授权由调用方完成。
关联：MemoryBatchReviewer 和显式卡片 Mutation 使用。
"""
from __future__ import annotations

from agent.types.memory.claim_evidence import MemoryEvidenceConfig
import re





# 更正、遗忘等请求常以“更正一下：”“我改主意了：”开头，不能只看句首。


def explicit_user_statement(text: str, kind: str | None = None, *, config: MemoryEvidenceConfig | None = None) -> bool:
    """用户原文是否明确陈述或要求修改；kind 为空时接受任一类别的句首陈述。"""
    config = config or MemoryEvidenceConfig()
    text = text.strip()
    if any(marker in text for marker in config.explicit_requests):
        return True
    openings = config.explicit_openings.get(kind, ()) if kind else tuple(
        marker for markers in config.explicit_openings.values() for marker in markers)
    return any(text.startswith(marker) for marker in openings)


def substantive_outcome(text: str, *, config: MemoryEvidenceConfig | None = None) -> bool:
    """通用执行状态不能单独证明卡片产生了业务收益或损害。"""
    config = config or MemoryEvidenceConfig()
    return bool(text.strip()) and text.strip().casefold().rstrip(".!。！") not in config.generic_outcomes


def experience_outcome_signals(text: str, *, config: MemoryEvidenceConfig | None = None) -> tuple[bool, bool]:
    """提取轻量成败线索；先排除否定的成功表达，避免把“未找到成功方案”误判成成功。

    只在同一短分句中识别有限的否定形式，不跨标点吞掉后续真实成功结果。
    这是 Reviewer 与 Validator 共用的保守检查，不替代完整语义判断。
    """
    config = config or MemoryEvidenceConfig()
    affirmative, negated_count = config.negated_success.subn("", text)
    return bool(config.positive_outcome.search(affirmative)), bool(negated_count or config.negative_outcome.search(text))


def has_source_overlap(claim: str, evidence: str, *, config: MemoryEvidenceConfig | None = None) -> bool:
    config = config or MemoryEvidenceConfig()
    source = evidence.casefold()
    terms = [word.casefold() for word in config.latin_terms.findall(claim)]
    terms.extend(segment[index:index + 2] for segment in config.han_terms.findall(claim)
                 for index in range(len(segment) - 1))
    return any(term not in config.generic_terms and term in source for term in terms)


def explicit_source_exclusion(evidence: str, *, config: MemoryEvidenceConfig | None = None) -> bool:
    """An explicit attribution exclusion cannot establish an opposite personal trait.

    A separate first-person statement remains eligible. This narrow guard does not
    decide general retention value or infer a preference from negation.
    """
    config = config or MemoryEvidenceConfig()
    excluded = re.search(config.attribution_exclusion_pattern, evidence)
    personal = re.search(config.personal_statement_pattern, evidence)
    return bool(excluded and not personal)


def unconfirmed_capability_only(evidence: str, *, config: MemoryEvidenceConfig | None = None) -> bool:
    """Reject only statements wholly consisting of an unanswered capability check."""
    config = config or MemoryEvidenceConfig()
    clauses = [clause.strip() for clause in re.split(config.clause_separator_pattern, evidence) if clause.strip()]
    return bool(clauses and all(re.search(config.unconfirmed_capability_pattern, clause)
                               for clause in clauses))


def confirmed_event_schedule(text: str, *, config: MemoryEvidenceConfig | None = None) -> bool:
    """A stated fixed event schedule is scoped state, unless expressed as a preference."""
    config = config or MemoryEvidenceConfig()
    if re.search(config.preference_pattern, text, re.I):
        return False
    event = config.event_pattern
    return bool(re.search(event + config.fixed_event_pattern + event, text)
                and re.search(config.recurrence_pattern, text))


_HAN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
               "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_HAN_NUMBER = re.compile(r"[零〇一二两三四五六七八九十百]+")


def _han_number(match: re.Match) -> str:
    token = match.group()
    if not set(token) & {"十", "百"}:
        return "".join(str(_HAN_DIGITS[char]) for char in token)
    total = current = 0
    for char in token:
        if char in _HAN_DIGITS:
            current = _HAN_DIGITS[char]
        else:
            total += (current or 1) * (10 if char == "十" else 100)
            current = 0
    return str(total + current)


def unsupported_anchors(claim: str, evidence: str, *, config: MemoryEvidenceConfig | None = None) -> tuple[str, ...]:
    # 卡片常把原文“两秒”写成“2 秒”，数字锚点也接受原文中的中文数字。
    config = config or MemoryEvidenceConfig()
    quoted = evidence.casefold() + "\n" + _HAN_NUMBER.sub(_han_number, evidence)
    missing = {anchor for anchor in config.claim_anchors.findall(claim) if anchor.casefold() not in quoted}
    source_numbers = set(config.numeric_anchors.findall(quoted))
    missing.update(anchor for anchor in config.numeric_anchors.findall(claim) if anchor not in source_numbers)
    return tuple(sorted(missing))

