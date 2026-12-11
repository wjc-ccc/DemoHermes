"""Gateway scheduling and request policies (seconds and characters)."""
from agent.types.config import PolicyConfig, PositiveInt, PositiveFloat, NonNegativeInt


class GatewayConfig(PolicyConfig):
    workers: PositiveInt = 2
    ask_timeout: PositiveFloat = 120.0
    poll_interval: PositiveFloat = 0.5
    shutdown_timeout: PositiveFloat = 2.0
    queue_size: NonNegativeInt = 0
    reply_preview_chars: PositiveInt = 300
    help_text: str = "可用命令：/new 或 /reset 新开会话；/help 查看帮助。其他内容直接对话。"
    failure_text: str = "处理失败，请稍后重试。"
    reset_commands: tuple[str, ...] = ("/new", "/reset")
    help_commands: tuple[str, ...] = ("/help",)
