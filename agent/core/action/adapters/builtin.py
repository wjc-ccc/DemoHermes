"""默认工具适配只传递可信调用身份；资源语义由能力模块提供。"""
from dataclasses import replace


class BuiltinToolAdapter:
    def __init__(self, tool):
        self.tool = tool

    def effective_args(self, arguments):
        return dict(arguments)

    def resource(self, arguments, context):
        return None, None

    def invoke(self, arguments, context, *, idempotency_key):
        return self.tool.execute(dict(arguments),
            context=replace(context.invocation, idempotency_key=idempotency_key))

    def observations(self, result, arguments, context):
        return ()
