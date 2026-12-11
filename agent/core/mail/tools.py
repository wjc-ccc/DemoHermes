"""邮箱模块显式提供绑定工具，通知使用现有消息总线。"""
from .bind_tool import BindMailboxTool


class MailTools:
    def __init__(self, jobs, *, notify):
        self._tool = BindMailboxTool(jobs, notify=notify)

    def get_tools(self):
        return (self._tool,)
