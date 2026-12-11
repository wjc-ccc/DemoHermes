"""Perception 的预算、Anchor 构建/压缩和判官错误。"""
from __future__ import annotations


class AnchorCompactionError(Exception):
    """Anchor 覆盖账本或历史协议不合法。"""

    def __init__(self, code: str, detail: str | None = None) -> None:
        """保存稳定错误码，并保留仅供日志诊断的细节。"""
        self.code = code
        self.detail = detail
        super().__init__(detail or code)


class ContextJudgeError(Exception):
    """判官整体不可用：网络、鉴权、协议错误。"""

    def __init__(self, code: str, detail: str | None = None) -> None:
        """保存稳定错误码；detail 不含密钥和提交的状态。"""
        self.code = code
        self.detail = detail
        super().__init__(detail or code)


class AnchorBuildError(Exception):
    """一次 Anchor 模型调用或候选校验失败。"""

    def __init__(self, code: str, detail: str | None = None) -> None:
        """保存可供重试和 Trace 使用的稳定错误码。"""
        self.code = code
        self.detail = detail
        super().__init__(detail or code)
