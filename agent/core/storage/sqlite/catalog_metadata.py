"""User-facing table and column descriptions."""
TABLES = {
    "sessions": ("会话", "会话入口、当前槽和会话状态"),
    "session_anchors": ("会话", "当前 Anchor 的覆盖账本和五槽内容"),
    "admission_verdicts": ("会话", "历史工具结果的准入定案"),
    "turns": ("执行", "轮次事实、用量及环境快照"),
    "messages": ("执行", "有序消息及所属轮次"),
    "message_attachments": ("执行", "消息的非文本附件；正文在 messages.content_text"),
    "tool_calls": ("执行", "工具请求、结果和来源引用"),
    "perception_traces": ("Trace", "每轮感知轨迹；列表指标、构建与调用明细、完整请求上下文保存在同一行"),
    "memory_jobs": ("长期记忆", "提取与曝光反思任务、领取凭证和判定结果"),
    "memory_cards": ("长期记忆", "单一类别的原子事实或经验观察"),
    "memory_document_versions": ("文档", "按 document_id 保存 Markdown 内容版本与修改来源"),
    "memory_documents": ("文档", "已加载 Markdown 的用户、类型、路径和指纹；不保存正文"),
    "memory_traces": ("Trace", "Memory 轮次入口与前台执行结果"),
    "memory_runs": ("Trace", "实际执行及其步骤、历史快照与真实调用用量"),
    "memory_trace_run_links": ("Trace", "轮次与共享执行的真实来源关联"),
    "audit_events": ("审计", "管理操作记录"),
    "skill_versions": ("技能", "技能文件的备份版本；启动不读取"),
    "schema_migrations": ("系统", "已应用结构版本及校验和"),
    "eval_datasets": ("评测", "已发布的案例版本及内容指纹"),
    "eval_cases": ("评测", "场景、对话历史、预期记忆与忽略规则"),
    "eval_questions": ("评测", "自然提问、参考回答、证据与字段契约版本"),
    "eval_runs": ("评测", "绑定题库版本的模型运行与实现版本"),
    "eval_results": ("评测", "实际回答、问题指纹与语义审核结果"),
}

MEMORY_TRACE_FIELDS = {
    "trace_id": "一个真实轮次的 Memory 运行入口",
    "run_id": "一次实际执行；共享执行仅保存一份",
    "name": "实际操作名称，不使用事件类别枚举",
    "run_json": "执行步骤、历史输入与结果快照及物理调用证据",
    "source_refs_json": "程序核实的轮次与执行来源关系",
    "main_usage": "从 Perception 读取的主模型真实用量；缺失保持未知",
    "background_usage": "按物理调用标识去重的 Memory 后台用量；不对共享调用分摊",
    "background_status": "查询时从已关联后台任务计算的当前进度",
}

FIELDS = {
    "memory_pending": "成功完整轮次尚未安排提取",
    "keywords_json": "提取模型生成的具体检索词",
    "source_refs_json": "程序绑定的真实消息、工具或手册引用",
    "embedding_json": "向量缓存及模型型号",
    "claim_token": "当前领取凭证；隔离过期后台提交",
    "payload_json": "完整领域载荷；保留领域时间和 Anchor 原始格式",
    "facts_json": "Anchor 五槽内容：intent、changes、decisions、next_steps、excluded",
    "last_input_tokens": "最近一次主模型响应的输入 token",
    "cached_input_tokens": "供应商报告的缓存命中输入 token；缺失表示未测量",
    "user_message_id": "本轮用户消息",
    "error_text": "失败原因",
    "dataset_json": "题库元信息，不重复保存案例列表",
    "case_json": "对话场景，不重复保存问题列表",
    "question_json": "黄金问题、证据、参考答案和语义标准",
    "question_schema_version": "题目字段契约版本；内容随题库版本发布",
    "history_end_turn_id": "本题可读取历史的最后一轮，禁止未来信息",
    "slot_key": "事实对象和稳定属性形成的唯一槽位；经验为空",
    "environment_json": "本轮环境快照",
    "revision": "乐观并发版本；修改时校验预期版本",
    "card_revision": "本次经验评判实际曝光的卡片修订号",
    "used_count": "实际注入主模型的轮次数，同轮只计一次",
    "judge_count": "已计入当前主模型统计的JEV使用判定次数",
    "effective_count": "建议有执行证据落实的次数",
    "helpful_count": "执行后有正向结果支持的次数",
    "harmful_count": "执行后有负向结果支持的次数",
    "is_current": "此入口是否选中该会话；同一入口最多一个",
    "session_key": "入口路由键",
    "scope_key": "明确的归属范围",
    "source_type": "信息来源类型",
    "source_id": "产生信息的消息、工具或程序标识",
    "lease_expires_at": "领取过期时间，UTC 毫秒",
    "input_json": "具有任务类型的输入",
    "result_json": "已提交结果与幂等记录",
    "ai_json": "模型自报信息",
    "runtime_json": "运行时观测",
    "dataset_version": "案例集内容版本；独立于数据库结构与提取器版本",
    "schema_version": "评测示例字段契约版本",
    "requires_semantic_review": "自动关键词检查后仍需按语义标准复核",
}

DOCUMENT_FIELDS = {
    "document_id": "文档标识；历史版本与 Trace 使用此 ID 关联",
    "scope_key": "文档归属范围；隔离租户、项目及同名用户",
    "user_id": "用户文档的所属用户；共享规则文档为空",
    "type": "文档类型：compliance_rule、project_rule 或 long_term_fact",
    "path": "Markdown 文件位置；旧历史未登记路径时暂为空，下次读取后补齐",
    "content_hash": "最近登记的有效内容 SHA-256；正文存于版本表",
    "last_loaded_at": "最近一次登记加载的时间，UTC Unix 毫秒",
}
DOCUMENT_VERSION_FIELDS = {
    "document_id": "关联 memory_documents.document_id；每个文档独立维护历史",
    "revision": "该文档内递增的版本号",
    "content": "此版本的完整 Markdown 正文",
    "content_hash": "此版本正文的 SHA-256",
    "actor": "版本来源或修改者，例如 human、model、system",
    "reason": "生成此版本的原因，例如外部编辑、模型修改或恢复版本",
    "source_ref": "修改所依据的消息等来源引用",
    "created_at": "此版本记录的时间，UTC Unix 毫秒",
}


TOOL_CALL_FIELDS = {
    "arguments_json": "完整工具参数对象",
    "result_json": "执行结果。text 回注模型，其余键给程序读取",
    "error_text": "失败原因",
    "effect_state": "Action 效果状态",
    "readback_reference": "这次读取指向的卡片或消息，例如 card:id",
    "provider_tool_call_id": "模型协议里的工具调用标识",
}


def field_description(name, *, table=None):
    if table == "tool_calls" and name in TOOL_CALL_FIELDS:
        return TOOL_CALL_FIELDS[name]
    if table == "memory_documents" and name in DOCUMENT_FIELDS:
        return DOCUMENT_FIELDS[name]
    if table == "memory_document_versions" and name in DOCUMENT_VERSION_FIELDS:
        return DOCUMENT_VERSION_FIELDS[name]
    if table in ("memory_traces","memory_runs","memory_trace_run_links") and name in MEMORY_TRACE_FIELDS:
        return MEMORY_TRACE_FIELDS[name]
    if name in FIELDS:
        return FIELDS[name]
    if name.endswith("_at"):
        return "UTC Unix 毫秒"
    if name.endswith("_id") or name == "id":
        return "对象或关联对象标识"
    if name.endswith("_json"):
        return "具有明确领域类型的结构化 JSON"
    return {"status":"显式状态","sequence_no":"会话内顺序","seq_id":"会话内消息顺序",
            "created_by":"创建者","changed_by":"修改者","change_reason":"修改原因",
            "author":"事件作者","key":"作用域内状态键","value_type":"精确值类型"}.get(name,name)


OBSERVATION_MODULES = [
    dict(id="conversation", label="会话与执行", order=0, traces=[]),
    dict(id="trace", label="Trace", order=1, traces=["perception", "memory"]),
    dict(id="memory", label="长期记忆", order=2, traces=[]),
    dict(id="action", label="Action", order=3, traces=[]),
    dict(id="skills", label="技能", order=4, traces=[]),
    dict(id="evaluation", label="评测", order=5, traces=[]),
    dict(id="system", label="系统与审计", order=6, traces=[]),
    dict(id="other", label="其他", order=7, traces=[]),
]
_TABLE_MODULES = {
    **dict.fromkeys(("sessions", "session_anchors", "admission_verdicts", "turns", "messages",
                     "message_attachments", "tool_calls"), "conversation"),
    **dict.fromkeys(("memory_cards", "memory_jobs", "memory_documents", "memory_document_versions"), "memory"),
    **dict.fromkeys(("memory_traces", "memory_runs", "memory_trace_run_links", "perception_traces"), "trace"),
    "skill_versions": "skills", "audit_events": "system", "schema_migrations": "system",
}
_TABLE_ORDER = ["sessions", "session_anchors", "admission_verdicts", "turns", "messages", "message_attachments", "tool_calls",
    "perception_traces", "memory_cards", "memory_jobs",
    "memory_documents", "memory_document_versions", "memory_traces", "memory_runs", "memory_trace_run_links",
    "action_turns", "action_items", "action_attempts", "action_events", "action_observations",
    "action_approvals", "action_contracts", "action_resource_claims", "action_plans", "action_steps",
    "action_patches", "action_artifacts", "action_gate_decisions"]
FIELD_GROUPS = ["Identity & relations", "Content", "Status & results", "API usage", "Timestamps", "Raw payload"]


def table_metadata(name):
    module_id = _TABLE_MODULES.get(name, "action" if name.startswith("action_") else
        "evaluation" if name.startswith("eval_") else "other")
    module = next(module for module in OBSERVATION_MODULES if module["id"] == module_id)
    return dict(module_id=module_id, group=module["label"], module_order=module["order"],
        order=_TABLE_ORDER.index(name) if name in _TABLE_ORDER else len(_TABLE_ORDER),
        description=TABLES.get(name, ("", ""))[1] or ("Action 运行事实与状态" if module_id == "action" else name))


def field_group(name):
    if name in {"usage", "usage_json", "main_usage", "background_usage", "input_token_count", "output_token_count", "input_tokens", "output_tokens"} or "cache" in name and "token" in name:
        return "API usage"
    if name.endswith("_at") or name in {"duration_ms", "started_at", "finished_at", "latency_ms"}:
        return "Timestamps"
    if name.endswith("_json") or name in {"calls", "items", "payload", "builds"}:
        return "Raw payload"
    if name == "id" or name.endswith("_id") or name in {"session_key", "scope_key", "sequence_no", "seq_id", "iteration", "readback_reference"}:
        return "Identity & relations"
    if name in {"status", "error", "error_text", "effect_state", "finish_reason", "decision", "revision"} or name.endswith(("_count", "_status", "_error_code")):
        return "Status & results"
    return "Content"
