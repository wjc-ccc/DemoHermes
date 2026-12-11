"""Bounded trace, event and HTTP observation settings."""
from agent.types.config import PolicyConfig, PositiveInt, PositiveFloat


class ObservabilityConfig(PolicyConfig):
    trace_window: PositiveInt = 100
    event_queue_size: PositiveInt = 500
    sse_heartbeat: PositiveFloat = 15.0
    default_page_size: PositiveInt = 50
    max_page_size: PositiveInt = 100
    max_filter_options: PositiveInt = 40
    error_detail_chars: PositiveInt = 300
    audit_preview_chars: PositiveInt = 500
    tool_preview_chars: PositiveInt = 100
    audit_list_limit: PositiveInt = 20
    max_audit_list_limit: PositiveInt = 500
