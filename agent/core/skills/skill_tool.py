"""
UseSkillTool — 技能调用工具（Skill 与 Tool 体系的桥梁）

LLM 看到 system prompt 里的 Level 1 技能摘要后，
通过调用本工具加载某个技能的完整说明（作为工具结果回注），
随后按说明执行任务。这样「技能调用」复用了「工具调用」的全套链路，
Loop 无需为 Skill 单开分支。

可加载范围严格等于本 turn 冻结的 SkillSnapshot。
快照里没有的技能加载不到；同 turn 内写回文件不改变已冻结的正文。
ToolInvocationContext 传入本轮冻结的技能快照。
"""
from __future__ import annotations

from agent.core.tools.base import Tool
from agent.types.builtin_tools import UseSkillToolPolicy
from agent.types.tools import ToolCallResult, ToolInvocationContext, tool_output
from agent.core.skills.registry import SkillRegistry
from agent.types.skills import SkillSnapshot


class UseSkillTool(Tool):
    name = "use_skill"
    description = (
        "加载指定技能（Skill）的完整使用说明。当用户请求与 system prompt 中"
        "列出的某个技能匹配时，先调用本工具获取详细步骤，再按步骤执行。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "skill_name": {
                "type": "string",
                "description": "技能名称，必须是 system prompt 中列出的技能名",
            }
        },
        "required": ["skill_name"],
    }
    action_contract = UseSkillToolPolicy.action_contract

    def __init__(self, registry: SkillRegistry):
        self._registry = registry

    def execute(self, arguments: dict, *, context: ToolInvocationContext) -> ToolCallResult:
        skill_name = str(arguments.get("skill_name", "")).strip()
        if not skill_name:
            return ToolCallResult(ok=False, error="缺少参数 skill_name")

        snapshot = context.skills
        if not isinstance(snapshot, SkillSnapshot):
            snapshot = self._registry.freeze()
        ref = snapshot.load(skill_name)
        if ref is None:
            available = [item.name for item in snapshot.selected]
            return ToolCallResult(
                ok=False,
                error=f"技能不可用: {skill_name}（本轮可用: {available}）",
            )
        return ToolCallResult(ok=True, output=tool_output(
            snapshot.render_loaded(ref.name), skill_name=ref.name, content_hash=ref.content_hash,
        ))
