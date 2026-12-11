"""召回与冻结使用同一段完整经验文本和围栏预算。"""

from agent.types.prompt import PromptConfig


def experience_entry(reference: str, reason: str, content: str) -> str:
    for tag in ("memory-context", "memory-layer", "memory-experiences"):
        content = content.replace(f"<{tag}", f"&lt;{tag}")
        content = content.replace(f"</{tag}>", f"&lt;/{tag}&gt;")
    return f"[{reference}; {reason}]\n{content}"


def experience_block(entries, *, note=None) -> str:
    note = PromptConfig().memory_experience_note if note is None else note
    return "<memory-experiences>\n" + note + "\n" + "\n\n".join(entries) + "\n</memory-experiences>"


def experience_content(values) -> str:
    """经验正文从唯一的结构化正文生成。"""
    return "\n".join(
        f"{label}：{values[name]}"
        for label, name in (
            ("条件", "applicability"),
            ("动作", "action"),
            ("结果", "outcome"),
            ("限制", "limitations"),
        )
    )


def card_text(card) -> str:
    return (
        experience_content(card.payload)
        if card.kind.value == "reusable_experience"
        else card.payload["content"]
    )


def card_references(card) -> tuple[str, ...]:
    return tuple(
        ("tool" if ref.source_type == "tool_call" else ref.source_type)
        + ":"
        + ref.source_id
        for ref in card.source_refs
    )


def card_maturity(card, prior=None) -> float:
    from agent.types.memory.experience import MemoryExperienceConfig
    prior = MemoryExperienceConfig().maturity_prior if prior is None else prior
    return (card.helpful_count - card.harmful_count) / (
        card.helpful_count + card.harmful_count + prior
    )
