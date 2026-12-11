"""记忆内部依赖的实际检索和文档登记接口。"""
from typing import Protocol
from agent.types.memory.snapshot import MarkdownBookSnapshot
from agent.types.memory.scope import IdentityScope


class DocumentRegistry(Protocol):
    def register(self, snapshot: MarkdownBookSnapshot) -> str: ...


class ExperienceRetriever(Protocol):
    def recall(self, scope: IdentityScope, query: str, *, limit: int = 3): ...
