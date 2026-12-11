"""Runtime policies for probe_anchor_eval.py."""
from agent.types.config import PolicyConfig


class ProbeAnchorEvalConfig(PolicyConfig):
    main_mode: str = 'active'
    main_max_judged: int = 0
    main_enabled: bool = False
    main_compression_trigger_tokens: int = 32768
