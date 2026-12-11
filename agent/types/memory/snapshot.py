"""单个 Turn 使用的不可变 Memory 快照。"""
from __future__ import annotations
from html import escape
from pydantic import BaseModel, ConfigDict, Field
from agent.types.memory.trace import MemoryStep
from agent.types.memory.layers import MemoryLayer
from agent.types.memory.scope import IdentityScope
from agent.types.perception.snapshot import ContextBlock
from agent.types.prompt import PromptConfig


# 职责：携带文档正文、经验召回、来源版本和非致命诊断，并自己渲染成上下文块。
# 边界：不读取文件，也不决定上下文优先级；render 只读快照字段。
# 关联：MemoryContextLoader 创建快照，PerceptionBuilder 调用 render。

def _sanitize(text: str) -> str:
    return (
        text.replace("<memory-context", "&lt;memory-context")
        .replace("</memory-context>", "&lt;/memory-context&gt;")
        .replace("<memory-layer", "&lt;memory-layer")
        .replace("</memory-layer>", "&lt;/memory-layer&gt;")
    )


class MemoryDiagnostic(BaseModel):
    """冻结过程中产生的非致命诊断，不参与上下文决策。"""

    model_config = ConfigDict(frozen=True)

    code: str
    message: str = ""


class ExperienceEntry(BaseModel):
    """选入本轮经验段的一条命中；没有卡片版本的命中也会渲染。"""

    model_config = ConfigDict(frozen=True)

    reference: str
    match_reason: str
    content: str
    card_id: str | None = None
    revision: int | None = None

    def render(self) -> str:
        from agent.core.memory.experience_rendering import experience_entry
        return experience_entry(self.reference, self.match_reason, self.content)


## 转化为markdown快照 
class MarkdownBookSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True)

    path: str
    layer: MemoryLayer
    type: str
    scope: IdentityScope
    content: str
    content_hash: str


class LoadedDocument(BaseModel):
    """本轮已加载的一份手册及其注入来源名。"""

    model_config = ConfigDict(frozen=True)

    source: str
    book: MarkdownBookSnapshot
    reference: str | None = None


## 所有类型的memory的核心字段 用于按照存在情况提取对应路径下的记忆
class MemorySnapshot(BaseModel):
    """Memory → Perception 的稳定 Interface；同一 Turn 内不可变。"""

    model_config = ConfigDict(frozen=True)

    scope: IdentityScope
    session_id: str
    built_at: float
    diagnostics: tuple[MemoryDiagnostic, ...] = ()
    documents: tuple[LoadedDocument, ...] = ()
    experience_entries: tuple[ExperienceEntry, ...] = ()
    trace_steps: tuple[MemoryStep, ...] = Field(default=(), exclude=True)
    prompts: PromptConfig = Field(default_factory=PromptConfig, exclude=True)

    def document_sections(self):
        return tuple((document, '<memory-layer layer="{}" source="{}">\n{}\n</memory-layer>'.format(
            document.book.layer.value, escape(document.source, quote=True), _sanitize(document.book.content)))
            for document in self.documents if document.book.content.strip())

    def render_manual(self) -> str:
        sections = [text for _, text in self.document_sections()]
        prompt = "<memory-context>\n" + self.prompts.memory_context_note
        if sections:
            prompt += "\n\n" + "\n\n".join(sections)
        return prompt + "\n</memory-context>"

    def render_experience(self) -> str | None:
        from agent.core.memory.experience_rendering import experience_block
        if not self.experience_entries:
            return None
        return experience_block([entry.render() for entry in self.experience_entries],
                                note=self.prompts.memory_experience_note)

    def render(self) -> tuple[ContextBlock, ...]:
        """手册作为固定上下文；轮次经验由 Loop 写入带来源标记的会话消息。"""
        return (ContextBlock(kind="memory_manual", content=self.render_manual()),)
