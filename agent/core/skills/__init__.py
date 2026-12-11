"""
agent/core/skills 包 — 技能系统（程序性资产）

技能 = 放在 data/skills 里的 Markdown 说明：
    - Level 1：name + 描述，进入本轮冻结的摘要
    - Level 2：完整正文，LLM 调用 use_skill 时从这份快照加载

两个面：
    SkillRegistry    只读目录：扫描、选择、冻结
    SkillRepository  版本库：追加备份、导入、改属主、恢复文件

目录约定：
    data/skills/<skill_name>/SKILL.md
    source: system   直接导入，默认
    source: user     人编写，必须带 owner
"""
from agent.core.skills.base import SkillParseError, normalize_skill_name
from agent.core.skills.registry import SkillRegistry
from agent.core.skills.repository import SkillRepository
from .skill_tool import UseSkillTool

__all__ = ['SkillParseError', 'SkillRegistry', 'SkillRepository', 'UseSkillTool', 'normalize_skill_name']
