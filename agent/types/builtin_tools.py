"""Built-in tool policy defaults and per-tool/operation overrides; no runtime imports."""
from pydantic import Field
from agent.types.config import PolicyConfig, PositiveInt
from agent.types.action.policy import ToolPolicy
from agent.types.tools import ActionContract

def _read_policy(when: str, when_not: str, timeout: float) -> ToolPolicy:
    return ToolPolicy(
        when_to_use=when,
        when_not_to_use=when_not,
        effect="read",
        risk="low",
        max_calls_per_turn=64,
        timeout_s=timeout,
    )

def _write_policy(when: str, when_not: str, timeout: float) -> ToolPolicy:
    return ToolPolicy(
        when_to_use=when,
        when_not_to_use=when_not,
        effect="write",
        risk="medium",
        idempotency="non_idempotent",
        max_calls_per_turn=64,
        timeout_s=timeout,
    )

class ReadFileToolPolicy:
    description = '读取本机文本文件，并带上行号。file_path 必须是绝对路径。默认最多返回 2000 行；更长的文件用 offset 和 limit 续读。结果标明部分视图时，这次阅读不能作为 edit_file 或 write_file 的依据。不能读目录。图片和 PDF 请改用 bash。'
    _policy = _read_policy(
            "需要查看文件的具体内容时使用",
            "不要用它列目录、按文件名搜索或按内容搜索",
            60,
        )
    action_contract = ActionContract(policy=_policy)


class WriteFileToolPolicy:
    description = '新建文件，或用完整内容覆盖已有文件。不追加。file_path 必须是绝对路径。覆盖已有文件前，本会话必须先用 read_file 完整读取它。局部修改请用 edit_file。'
    _policy = _write_policy(
            "新建文件，或在完整读过之后整文件重写",
            "不要用它做局部替换，也不要在没读过已有文件时覆盖",
            60,
        )
    action_contract = ActionContract(policy=_policy)


class EditFileToolPolicy:
    description = '对已有文本文件做精确字符串替换。file_path 必须是绝对路径。本会话必须先用 read_file 完整读取该文件。old_string 必须和文件里的原文一致，默认只能出现一次。多处替换时设置 replace_all 为 true。不是正则。'
    _policy = _write_policy(
            "已经完整读过文件，并且只改其中一段时使用",
            "不要用它新建文件，也不要在没读过或只读了部分视图时使用",
            60,
        )
    action_contract = ActionContract(policy=_policy)


class GlobToolPolicy:
    description = '按文件名模式查找文件。pattern 支持 ** 和一层花括号。path 如果提供，必须是绝对路径；不提供时从当前会话工作目录开始。结果按修改时间从新到旧排列，最多 100 条。默认包含被 git 忽略的文件。'
    _policy = _read_policy(
            "知道文件名或扩展名、要列出匹配路径时使用",
            "不要用它读取文件内容或按文本搜索",
            120,
        )
    action_contract = ActionContract(policy=_policy)


class BashToolPolicy:
    description = '在本机执行 shell 命令，用于测试、安装、git 和解释器。Windows 上实际运行 PowerShell，其他系统运行 bash。同一会话会记住工作目录；环境变量不跨命令保留。默认超时 120 秒，最长 600 秒。超时或 run_in_background 为 true 时，命令转入后台并返回输出文件。读文件、改文件、按名查找和按内容搜索不要用本工具。'
    _policy = ToolPolicy(
            when_to_use="需要运行测试、安装依赖、git 或解释器时使用",
            when_not_to_use="不要用它读取、修改、按文件名查找或按内容搜索文件",
            effect="write",
            risk="medium",
            idempotency="non_idempotent",
            max_calls_per_turn=64,
            timeout_s=600,
        )
    action_contract = ActionContract(policy=_policy)


class GrepToolPolicy:
    description = '用 ripgrep 语法搜索文件内容。pattern 是正则。output_mode 默认 files_with_matches，也可以是 content 或 count。默认尊重 .gitignore。要搜索被忽略的文件，把该文件的绝对路径传给 path。path 如果提供，必须是绝对路径；不提供时从当前会话工作目录开始。'
    _policy = ToolPolicy(
            when_to_use="知道要找的文本或正则、但还不知道它在哪个文件里时使用",
            when_not_to_use="不要用它读取整个文件，也不要用它按文件名查找",
            effect="read",
            risk="low",
            max_calls_per_turn=64,
            timeout_s=120,
        )
    action_contract = ActionContract(policy=_policy)


class CalculatorToolPolicy:
    description = '计算数学表达式的值。支持 + - * / // % ** 、括号以及 abs/round/min/max/sqrt 函数。需要精确计算时务必调用本工具，不要口算。'
    _policy = ToolPolicy(when_to_use=description, when_not_to_use="不用于产生业务写入")
    action_contract = ActionContract(policy=_policy)


class MemorySearchToolPolicy:
    description = '按关键词检索当前用户的记忆卡片、历史对话和原始资料。已知message/tool/card/document的ID时按主键精确查找，不依赖正文关键词。返回reference与read_offset；读取命中片段时原样传给memory_read的reference/offset，不拼接文件路径。'
    _policy = ToolPolicy(when_to_use=description, when_not_to_use="不用于产生业务写入")
    action_contract = ActionContract(policy=_policy)


class MemoryReadToolPolicy:
    description = '按 memory_search 返回的引用读取记忆卡片、对话原文、工具结果或已登记 Markdown；卡片证据中的 manual:版本号 可读取历史 MEMORY.md。已知ID可直接读取，不必先搜索；原样复制引用，不把数据库ID当文件路径。长内容使用offset翻页，或用query定位正文关键词；只能读取当前用户范围内的资料。'
    _policy = ToolPolicy(when_to_use=description, when_not_to_use="不用于产生业务写入")
    action_contract = ActionContract(policy=_policy)


class MemoryEditToolPolicy:
    description = '更正、删除当前用户已有的记忆卡片，或读取、替换、恢复当前用户的 MEMORY.md。不能新建卡片：用户陈述的新信息由后台自动提炼，无需调用本工具。仅询问已记录信息、比较历史值、请你回忆或总结时，只检索读取，不执行 card_update/card_delete。card_update/card_delete 先用 memory_search 找到卡片，card_id 与 expected_revision 取自命中结果；事实卡修改正文和关键词；经验卡修改结构化经验字段。卡片修改在本轮对话正常完成时一起落库；完成后才能确认已更正或删除。替换 MEMORY.md 时，先在同一轮调用 manual_get；manual_replace 必须同时提交 content、该次返回的 hash 作为 expected_hash，以及非空 reason。revision 只用于 manual_restore，不能代替 expected_hash。'
    _policy = ToolPolicy(when_to_use="用户明确更正已有记忆或个人手册",
            when_not_to_use="不用于创建事实卡或改变类别",
            effect="write", risk="medium", permission="user", idempotency="keyed",
            key_fields=("operation", "card_id", "expected_revision", "expected_hash", "revision"))
    _card = _policy.model_copy(update={"precondition_field": "expected_revision", "deferred_commit": True})
    _manual = _policy.model_copy(update={"precondition_field": "expected_hash"})
    _operations = {
            "manual_get": ToolPolicy(when_to_use=description, when_not_to_use="不用于产生业务写入"),
            "card_update": _card, "card_delete": _card,
            "manual_replace": _manual, "manual_restore": _manual,
        }
    action_contract = ActionContract(policy=_policy, operations=_operations)


class ScheduleToolPolicy:
    description = '为当前用户登记、查看或删除定时任务，到点后会在新会话里执行并把结果推送给用户。kind=prompt：到点执行 text 描述的任务；kind=mail：按时间检查当前用户已绑定的网易邮箱新邮件，值得时提醒用户，text 可写提醒偏好。时间三选一：at（一次性，HH:MM 表示下一次出现，或 YYYY-MM-DD HH:MM）、daily（每天 HH:MM）、every_minutes（间隔分钟）。需要知道当前时间时先调用 action=list。'
    _policy = ToolPolicy(
            when_to_use="用户要求定时提醒、周期执行某件事，或订阅新邮件提醒时使用",
            when_not_to_use="不用于立即执行的任务",
            effect="write", risk="low", permission="user", idempotency="non_idempotent",
        )
    _operations = {
            "list": ToolPolicy(when_to_use="查看当前用户的定时任务和当前时间", when_not_to_use="不用于修改任务"),
        }
    action_contract = ActionContract(policy=_policy, operations=_operations)


class BindMailboxToolPolicy:
    description = '为当前用户绑定网易邮箱（163.com / 126.com / yeah.net），之后有新邮件时在当前私聊提醒。需要邮箱地址和客户端授权码（网页邮箱「设置 → POP3/SMTP/IMAP」开启 IMAP 后生成，不是登录密码）。会先登录验证，通过后才保存并开始定时检查。'
    _policy = ToolPolicy(
            when_to_use="用户要绑定网易邮箱、提供邮箱授权码以接收新邮件提醒时使用",
            when_not_to_use="不用于读取或发送邮件",
            effect="write", risk="low", permission="user", idempotency="non_idempotent",
        )
    action_contract = ActionContract(policy=_policy)


class UseSkillToolPolicy:
    description = '加载指定技能（Skill）的完整使用说明。当用户请求与 system prompt 中列出的某个技能匹配时，先调用本工具获取详细步骤，再按步骤执行。'
    _policy = ToolPolicy(when_to_use=description, when_not_to_use="不用于产生业务写入")
    action_contract = ActionContract(policy=_policy)


class ToolPolicyConfig(PolicyConfig):
    policies: dict[str, ToolPolicy] = Field(default_factory=dict)
    operations: dict[str, dict[str, ToolPolicy]] = Field(default_factory=dict)
    artifact_threshold_chars: PositiveInt = 8192
