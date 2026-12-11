"""Module policy defaults; values are validated and immutable."""
from __future__ import annotations
from dataclasses import dataclass
from agent.types.config import positive_int as _positive_int, finite_number




@dataclass(frozen=True)
class MemoryExtractionConfig:
    """控制来源切块宽度。

    切块宽度按字符计；完整来源保留偏移量，不估算 token。
    """

    error_detail_chars: int = 500
    fragment_max_chars: int = 8_192
    fragment_overlap_cap: int = 128
    fragment_overlap_divisor: int = 8
    context_user_chars: int = 512
    related_card_limit: int = 8
    card_page_size: int = 100
    card_scan_limit: int = 400

    def __post_init__(self) -> None:
        for name in ("error_detail_chars", "fragment_max_chars", "fragment_overlap_divisor", "context_user_chars",
                     "related_card_limit", "card_page_size", "card_scan_limit"):
            _positive_int(name, getattr(self, name))
        _positive_int("fragment_overlap_cap", self.fragment_overlap_cap, minimum=0)
