"""Default policies for scripts/probe_real_agent.py; frozen datasets remain in their source modules."""
from agent.types.config import PolicyConfig


class ProbeRealAgentConfig(PolicyConfig):
    probestore_connect_timeout: int = 30
    live_probe_context_tokens: int = 98304
    live_probe_testchannel_ask_timeout: int = 240
    live_probe_max_iterations: int = 7
    live_probe_wait_memory_timeout: int = 100
    context_tokens: int = 98304
    live_probe_workers: int = 1
    live_probe_model_retries: int = 0
    live_probe_output_token_limit: int = 2048
    live_probe_compression_trigger_tokens: int = 45000
    live_probe_keep_recent_turns_when_enabled: int = 1
    live_probe_keep_recent_turns_otherwise: int = 2
    live_probe_max_attempts: int = 1
    live_probe_wait_memory_poll_interval: float = 0.5
