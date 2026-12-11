"""本地工具提供者；注册和执行统一交给 Tools。"""
from .bash_tools import BashTool
from .calculator_tools import CalculatorTool
from .file_tools import ReadFileTool, WriteFileTool, EditFileTool, GlobTool
from .grep_tool import GrepTool


class LocalTools:
    def get_tools(self):
        return (CalculatorTool(), ReadFileTool(), WriteFileTool(), EditFileTool(),
                GlobTool(), GrepTool(), BashTool())
