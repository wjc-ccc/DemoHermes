# Skill

技能是目录里的 `SKILL.md`。`agent/core/skills/` 负责解析、扫描、按调用者过滤、把本轮可见技能冻成快照，以及在文件内容变化时向 SQLite 追加备份。模型侧只注册一个工具 `UseSkillTool`（`name = "use_skill"`）。各技能的正文留在快照里，模型调用该工具时才作为工具结果进入会话。

## 1. 这个模块怎么做

### 数据怎么流动

磁盘文件是启动时的事实来源。`agent/core/runtime.py` 的 `build_runtime` 取 `data_root / "skills"`（`data_root` 缺省时是 `agent/core/provider.py` 的 `ROOT / "data"`），`mkdir` 后构造 `SkillRegistry(skill_dirs=[skills_root])`。`SkillRegistry.__init__` 立刻 `reload()`：对每个目录 `glob("*/SKILL.md")`，经 `agent/core/skills/base.py` 的 `load_skill` 得到 `agent/types/skills.py` 的 `Skill`，放进内存字典 `_skills`。接着 `SkillRepository(skills_root, db=storage.db).record(skills.loaded())` 按文件全文哈希决定要不要往表 `skill_versions` 插一行。这个 `SkillRepository` 实例不挂到 `AgentRuntime`。`AgentRuntime.skills` 保存的是 `SkillRegistry`。

同一轮对话只冻结一次。`agent/core/agent_loop.py` 的 `AgentLoop._freeze_skills` 从 `memory_scope.user_id` 取出调用者，调用 `SkillRegistry.freeze(user_id=...)`，得到冻结的 `SkillSnapshot`。`freeze` 不读数据库，只把可见技能收成 `SkillRef`（正文、`content_hash`、`source`、`owner`）。摘要不存在快照字段里：`SkillSnapshot.render()` 在有可见技能时产出一条 kind 为 `skill` 的 `ContextBlock`。`tool_context.with_skills(skill_snapshot)` 把这份快照放进 `ToolInvocationContext.skills`（以及已有的 action `ToolContext`）。`PerceptionBuilder.build(..., snapshots=(..., skill_snapshot, ...))` 只调用 `render()`，不读 `selected`。

`PerceptionBuilder._load_nonhistory` 按固定顺序收集各快照 `render()` 的块。`skill` 块非空时追加一条 `role=system` 的消息。`_items_from_nonhistory` 把 kind `skill` 标成 `Priority.P0`（与 `system_prompt` 同组）。这条消息的正文是快照里的固定抬头加每个可见技能一行 `- {name}: {description}`。`SkillRef.body` 不在这条消息里。

模型发出工具调用 `use_skill` 后，`UseSkillTool.execute` 用 `context.skills.load(skill_name)` 从本轮快照取 `SkillRef`，`output.text` 取 `snapshot.render_loaded(name)`。它以「已加载技能「{name}」…」开头，后面接 `ref.body`；其余键为 `skill_name` 与 `content_hash`。`AgentLoop` 经 `tool_handler.handle_batch` 执行后，`session.add_message(build_tool_message(record))` 把这段文字写入会话。下一轮迭代的 `PerceptionBuilder.build` 会把会话历史放进模型请求，技能正文由此进入模型上下文。模型不调用 `use_skill` 时，正文停在内存快照里，不进入模型消息。

`use_action` 为真时，`build_runtime` 调用 `build_action_runtime(..., skill_repository=skills)`。这里传入的 `skills` 是 `SkillRegistry`，不是 `SkillRepository`。`agent/core/action/bootstrap.py` 把已注册工具（含 `UseSkillTool`）包进 `BuiltinToolAdapter`。适配器仍调用 `UseSkillTool.execute`，不把 Markdown 当程序执行。`agent/core/action/adapters/resources.py` 的 `resource_for` 在工具名为 `use_skill` 时，资源标识为 `"skill:" + skill_name`，版本取快照里该 `SkillRef.content_hash`（快照里没有则为 `None`）。`BuiltinToolAdapter.observations` 在调用成功且 `result.data` 含 `content_hash` 时，记下同一对 `("skill:" + skill_name, content_hash)`。action 运行时的账本、守卫和重放不在本文展开。

`agent/core/storage/sqlite/document_registry.py` 的 `SqliteDocumentRegistry` 写的是 `memory_documents`，入参是记忆文档的 `MarkdownBookSnapshot`。`agent/core/storage/sqlite/markdown_documents.py` 的 `MarkdownDocuments` 读写的是记忆 Markdown 与 `memory_document_versions`。这两个文件没有 `skill`、`SKILL.md` 或 `skill_versions` 的读写。

### 内部逻辑和组成部分

包说明在 `agent/core/skills/__init__.py`：技能是程序性说明，分两级。Level 1 是名字和描述，进入本轮冻结摘要。Level 2 是完整正文，只在 `use_skill` 时从这份快照加载。对外符号是 `SkillParseError`、`SkillRegistry`、`SkillRepository`、`UseSkillTool`、`normalize_skill_name`。

**文件形态。** 扫描只认一层目录：`<skills_root>/<skill_name>/SKILL.md`。包内样例 `agent/core/skills/builtin/weekly_report/SKILL.md` 的 frontmatter 只有 `name: weekly_report` 和一行 `description`，后面是 Markdown 步骤。该样例不在 `build_runtime` 的 `skill_dirs` 里，启动不会扫到 `agent/core/skills/builtin/`。当前仓库 `data/skills/` 下另有被扫描的目录（例如 `lark-approval/SKILL.md`）。那种文件的 frontmatter 还可以带 `version`、`metadata` 等键；`load_skill` 只保留 `name`、`description`、`source`、`owner`，其余键丢掉，不因此判失败。

**解析。** `load_skill` 用 UTF-8 读全文。没有以 `---` 开头、或找不到闭合的 `\n---`，抛 `SkillParseError`。frontmatter 按行切 `key: value`，空行跳过，没有冒号的行抛错。这不是 YAML 解析器，不展开嵌套结构。`description` 若被双引号包成 JSON 字符串，`_unquote_frontmatter` 用 `json.loads` 还原。`source` 缺省 `system`，只允许 `user` 和 `system`。`system` 的 `owner` 为空。`user` 必须带 `valid_user_id` 接受的 `owner`（去掉空白后匹配 `^[A-Za-z0-9_.:@-]{1,128}$`），否则抛错。`name` 经 `normalize_skill_name`：空白和非法字符换成 `_`，去掉首尾 `_`，再转小写。规范化后的名字必须非空，且等于父目录名的 `lower()`，并匹配 `^[a-zA-Z0-9_-]+$`。目录名与 `name` 不一致、读文件 `OSError`，同样抛 `SkillParseError`。`SkillRegistry._scan_dir` 捕获该异常，打日志并跳过该文件。

**注册表。** `SkillRegistry` 是只读面。默认目录常量 `DEFAULT_SKILL_DIRS` 是 `ROOT / "data" / "skills"`，`build_runtime` 显式传入 `skill_dirs`，不走这个默认值。目录不存在则跳过。`glob` 结果按路径排序。同名时保留先扫到的，后到的打 error 日志并跳过，不覆盖。`reload` 先建完整字典再替换 `self._skills`。`register(skill)` 按名字直接写入，扫描路径不走它；`agent/` 里没有生产代码调用 `register`。`get` / `list_skills` / `loaded` 不做用户过滤。`visible_to`：`source != "user"` 的技能始终可见；`user` 技能只有调用者身份合法且等于 `owner` 才可见。`freeze` 对可见技能按 `name` 排序，返回 `SkillSnapshot`。没有候选人时 `selected` 为空，`render()` 返回空元组，Perception 不加技能消息。有候选人时，`render()` 的正文等于快照旁的抬头加各 `- {name}: {description}`。抬头要求模型在请求与描述匹配时先调用 `use_skill`。`render_loaded(name)` 给出该技能的工具回注正文；名字不在 `selected` 里返回 `None`。`Skill.content_hash` 是正文 `body` 的 SHA-256 十六进制前 16 位（`content_hash_of`），注释写明它标识本轮冻结的说明，不参与选择。`SkillRef` 的注释写明身份是正文哈希，不是数据库修订号。`Skill.render()` 只负责写回 `SKILL.md`，不参与给模型的正文。

**版本库。** `SkillRepository` 持有技能根目录、可选的 `db` 和 `threading.RLock`。`record` 在 `db is None` 时直接返回；否则在锁内对每个 `Skill` 调用 `_append_if_changed`。哈希与该技能最新一行相同则不插入。任何异常只记日志，不改变已经扫进注册表的技能。`import_skill` 把 `name` 规范化后，要求 `name`、`description`、`body` 都非空，路径必须落在根目录内（`_path_for` 用 `resolve` 后 `relative_to`）。已有文件若 `load_skill` 得到 `source=="user"`，或文件虽解析失败但能匹配 `(?m)^source:\s*user\b`，返回 `code="user_owned"`，不覆盖。否则写成 `source="system"`、`owner=""`。新文件的结果码是 `imported`，已有可解析文件是 `updated`。`assign_user` 要求合法技能名和合法 `owner`，文件必须能 `load_skill`，然后把内存对象改成 `source="user"` 并带上 `owner`，结果码 `assigned`。`restore(name, revision)` 从 `skill_versions` 读出该修订的 `body` 列写回文件，不调用 `reload`。注释写明调用方需要再扫描目录，注册表不会在这里更新。

写文件走 `_replace_text`：创建父目录，写入 `SKILL.md.tmp.{8位hex}`，再 `os.replace`。写出的文本来自 `Skill.render`：frontmatter 含 `name`、JSON 单行化的 `description`、`source`。`render` 里追加 `owner` 的两行目前是注释。正文若不以 `#` 开头，会补上 `# {name}`。因此 `assign_user` 返回的内存对象带有 `owner`，写到磁盘的文件没有 `owner`。

**工具桥。** `UseSkillTool` 继承 `agent/core/tools/base.py` 的 `Tool`。参数只有必填字符串 `skill_name`。`action_policy` 是 `ToolPolicy(when_to_use=description, when_not_to_use="不用于产生业务写入")`。`ToolPolicy` 其余字段用默认值：`source="builtin"`、`effect="read"`、`idempotency="read_only"`、`risk="low"`、`permission="any"`。`ToolPolicy.source` 的类型里有字面量 `"skill"`，`UseSkillTool` 没有把它设成 `"skill"`。代码和注释里没有另作说明这个字面量在本模块中的用途。

`execute` 在 `context.skills` 已是 `SkillSnapshot` 时，只从这份快照 `load`，正文用 `render_loaded`。名字不在 `selected` 里则 `ok=False`，错误文本列出本轮可用名字，不回退到磁盘。`build_runtime` 始终把 `SkillRegistry` 交给 `AgentLoop`，`_freeze_skills` 在注册表存在时返回的就是 `SkillSnapshot`（可以是空选择）。因此正常对话走这份快照。另一分支仅当 `context.skills` 不是 `SkillSnapshot`：调用 `self._registry.freeze()`，不传 `user_id`，`valid_user_id(None)` 为 `None`，快照里只有 system 技能。`skill_tool.py` 写明：可加载范围等于本 turn 冻结的 `SkillSnapshot`；同 turn 内写回文件不改变已冻结的正文。

### 什么时候被加载

进程装配时加载一次。`SkillRegistry.__init__` 调用 `reload()`，只读 `skill_dirs` 下已存在的 `*/SKILL.md`。解析失败或重名被跳过的文件不进入 `_skills`。`build_runtime` 之后没有代码再调用 `reload()`。运行中新增、删除或改写 `SKILL.md`，不会自动进入已经建好的注册表。

每一轮用户消息再加载一次视图，不重新读盘。`AgentLoop` 在 `begin_turn` 之后、迭代循环之前调用 `_freeze_skills`。`self.skills is None` 时返回 `None`；当前 `build_runtime` 总会传入注册表。`user_id` 来自 `memory_scope.user_id`。身份缺失或非法时，`freeze` 的快照里只有 system 技能（`user_id` 字段为 `""`）。摘要进入模型上下文的时机是该轮每一次 `PerceptionBuilder.build`：`render()` 非空就作为 kind `skill` 的系统消息交给后续组包。空快照不追加这条消息。

技能正文进入模型上下文的时机更晚：本轮某次迭代里模型调用了 `use_skill`，`UseSkillTool` 从冻结快照 `render_loaded` 取出正文，`AgentLoop` 把它记成工具消息，下一次迭代构建请求时这段历史才会被带上。第一次模型请求只有摘要和 `use_skill` 的工具 schema，没有各技能正文。本 turn 的 `ToolSnapshot.render()` 会带上 `use_skill` 的 schema，因为 `build_runtime` 执行了 `tools.register(UseSkillTool(skills))`，与计算器、文件、bash、日程工具一样进入 `ToolHandler.freeze`。schema 里没有技能正文。`ToolRegistry.get_schemas` 仍返回全部已注册 schema，只给环境快照审计用，不进入主上下文。

`AgentRuntime.describe` 的 `skills` 字段是 `list_skills()`，即已解析的全部名字，不做 `visible_to` 过滤。

`use_memory` 为真时，轮次提交还会读一次哈希，但那不是把技能装进模型。`AgentRuntime.on_turn_committed` 在 `memory is None` 时直接返回；否则 `EnvironmentSnapshotter.capture` 写入 `skill_versions={name: Skill.content_hash}`，键值来自当时内存里的 `SkillRegistry.get`，哈希的是正文 `body`，不是表 `skill_versions` 的修订号，也不是文件全文哈希。快照进 `turns.environment_json`（`execution_store.put_environment`）。`use_memory` 为假时 `environment` 为 `None`，这条路径不走。

### 什么时候更新

注册表的更新入口是 `reload()` 和 `register()`。生产装配只在构造时 `reload()` 一次。测试 `tests/skills/test_skill_repository.py` 会在导入或恢复之后显式 `reload()`，才能看到新文件。`import_skill`、`assign_user`、`restore` 改的是磁盘和（前两者还会）版本表，不改已经存在的 `SkillRegistry._skills`。`agent/` 生产代码不调用这三个方法；调用点在上述测试里。

`record` 在 `build_runtime` 扫描成功之后跑一遍。某个技能的文件全文哈希与 `skill_versions` 里该 `name` 的最大 `revision` 的 `content_hash` 相同，则不插入。不同，或还没有行，则 `revision` 从 1 或 `最新 + 1` 递增插入。写库失败不影响目录里已经加载的技能（测试 `test_version_record_failure_does_not_block_directory_load` 用会抛错的 `db` 覆盖了这条）。

`import_skill` 成功时先原子替换 `SKILL.md`，再 `_append_one`。对已有 system 技能再次导入会改文件并在哈希变化时追加修订。同名 user 技能拒绝覆盖。`assign_user` 同样先写文件再追加。当前 `Skill.render` 不写出 `owner`，写回的文件是 `source: user` 且没有 `owner`。下一次 `load_skill` 抛 `SkillParseError("user 技能必须带合法 owner")`，`reload` 会跳过该文件，`get(name)` 为 `None`。这与测试 `test_import_then_update_then_assign_user` 的断言不一致：该测试期望 `assign_user("flow", "alice")` 之后 `reload` 仍能得到 `owner=="alice"` 并被 `freeze(user_id="alice")` 看见。按当前 `render` 实际跑这个测试，重新扫描后 `get("flow")` 是 `None`（`SkillParseError`，日志为解析失败已跳过）。版本行仍会按内存对象插入，`source` 为 `user`，因为插入用的是 `_save` 里的 `Skill`，不是重新解析磁盘。

`restore` 只在 `db` 存在、路径合法、`revision >= 1` 且该行存在时，把该行 `body` 列原样写回文件。它不插入新修订，也不 `reload`。测试 `test_restore_is_visible_only_after_rescan` 与仓库注释一致：恢复后旧的注册表对象仍是恢复前的正文，`reload()` 之后才是指定修订。

同一轮里，`UseSkillTool` 读的是循环开始前的 `SkillSnapshot`。这一轮中途即使有人改了文件或另建了一个 `SkillRepository` 去 `import_skill`，本轮 `use_skill` 仍返回冻结时的 `body`。下一轮会重新 `freeze`，但仍然读当时的内存注册表；内存注册表要变，还得有人调用 `reload()`。生产路径没有这个调用。

## 2. 什么内容落到数据库

### 落了哪些内容、字段是什么

技能模块自己的表是 `agent/core/storage/sqlite/schema/014_skill_versions.sql` 的 `skill_versions`。文件头注释：技能版本只用于备份和恢复，启动不读这张表。`agent/core/storage/sqlite/migrations.py` 的 `migrate` 在 `RuntimeStorage.open` 时按文件名排序执行 `schema/*.sql`，因此会建这张表。`catalog_metadata.py` 的 `TABLES["skill_versions"]` 只是展示用标签：`("技能", "技能文件的备份版本；启动不读取")`。它不读写行。

列与约束：

| 列 | 定义 | 写入来源 |
| --- | --- | --- |
| `name` | `TEXT NOT NULL`，主键之一 | `Skill.name` |
| `source` | `TEXT NOT NULL`，`CHECK(source IN ('user','system'))` | `Skill.source` |
| `revision` | `INTEGER NOT NULL`，`CHECK(revision>=1)`，主键之一 | 该 `name` 已有最大修订加 1；没有行则为 1 |
| `description` | `TEXT NOT NULL` | 解析后的 `Skill.description`，不是整份 frontmatter |
| `body` | `TEXT NOT NULL` | `_file_text`：路径上的文件存在则是整份 `SKILL.md` 文本；否则退回 `Skill.render()` |
| `content_hash` | `TEXT NOT NULL` | `content_hash_of(上述全文)`，SHA-256 十六进制前 16 位 |
| `created_at` | `INTEGER NOT NULL` | `agent/core/storage/sqlite/codec.py` 的 `milliseconds()`，即 `int(time.time() * 1000)` |

主键是 `(name, revision)`。表上没有 `owner`。没有 `UPDATE` 或 `DELETE`。同一技能多行按修订号堆叠。

这张表的 `content_hash` 哈希的是整份文件。`Skill.content_hash`、`SkillRef.content_hash`、`use_skill` 返回的 `data["content_hash"]`、环境快照里的 `runtime.skill_versions` 哈希的是 frontmatter 之后的 `body`。两套哈希不是同一个值。环境快照也不写这张表。

`document_registry.py` 与 `markdown_documents.py` 不落技能行。

### 什么时候落库、为什么落库

`014_skill_versions.sql` 和 `SkillRepository` 的模块注释给出的理由是：目录才是启动事实，表只做备份；文件内容和最新版本不同时追加一版，供以后 `restore` 写回。代码和注释里没有另作说明要把技能正文提供给模型、做检索或做权限判断。

实际插入发生在两处：

1. `build_runtime` 在扫描之后调用 `record(skills.loaded())`。每个已成功解析的技能都会尝试比较哈希；只有全文哈希变了才 `INSERT`。
2. `import_skill` 和 `assign_user` 经 `_save` → `_append_one` → `_append_if_changed`。写出的文件与最新哈希不同才插入。生产装配不调用它们。`db is None` 时 `_append_one` 返回修订号 0，不写库。`build_runtime` 传入的是 `storage.db`。

`restore` 只读表、写文件，不新增行。`select`、`load_skill`、`use_skill` 都不写这张表。

`record` / `_append_one` 写库失败时记异常日志并吞掉，注册表保持扫描结果。注释写明记录失败不影响目录加载。

轮次环境快照是另一条写入，条件是记忆模块开着且轮次已提交。写入位置是 `turns.environment_json` 里的 `runtime.skill_versions`，内容是名字到正文哈希的映射，用来做运行观测。`environment_snapshot.py` 写明它不宣称可以精确复现完整模型请求。这不是 `skill_versions` 表。

### 什么时候被读出来用

启动加载技能时不 `SELECT` 这张表。`SkillRegistry.reload` 只读文件。

表的读取只有仓库内部两处：

- `_append_if_changed`：`SELECT revision, content_hash FROM skill_versions WHERE name=? ORDER BY revision DESC LIMIT 1`，用来决定是否追加以及新修订号。
- `restore`：`SELECT body, source FROM skill_versions WHERE name=? AND revision=?`。`body` 写回 `SKILL.md`，`source` 放进 `SkillChangeResult.source`。读失败或没有该行时结果码 `no_backup`，不改文件。

读出的修订不会自动变成模型上下文。`restore` 之后必须再 `SkillRegistry.reload()`，新的 `freeze` 才会冻进新正文；当前轮已经冻结的 `SkillSnapshot` 仍然用旧正文。模型要看到正文，仍要在新的一轮里调用 `use_skill`。

`catalog_metadata.TABLES` 的那句说明只在目录展示时被读，不参与技能选择。

本轮给模型的技能文本不来自这张表：摘要来自 `SkillSnapshot.render()`，正文来自 `render_loaded`，内容是快照里的 `SkillRef.body`。`use_skill` 成功时 `BuiltinToolAdapter` 用来做资源版本的也是这个正文哈希，不是 `revision`。

## 3. 这个模块为什么出现

### 出现的理由

`agent/core/skills/__init__.py` 把该包定义为技能系统，技能等于放在 `data/skills` 里的 Markdown 说明，并规定 Level 1 摘要与 Level 2 正文分开。`base.py` 写明文件只保留启动需要的字段；frontmatter 损坏、`name` 与目录名不一致、或 `user` 技能没有合法 `owner` 时整份跳过，不把无法确认的内容放进上下文。`registry.py` 写明启动只扫描目录，不读版本库；`freeze` 冻结本轮快照，列出可见技能的名字和描述，正文只在 `use_skill` 时展示；system 始终进入快照，user 技能要调用者身份合法且等于 `owner`。`skill_tool.py` 写明 `UseSkillTool` 是 Skill 与 Tool 体系的桥梁：模型看到 Level 1 摘要后调用本工具，完整说明作为工具结果回注，技能调用复用工具调用链路，`AgentLoop` 不必为 Skill 单开分支；可加载范围等于本轮冻结的 `SkillSnapshot`。`repository.py` 写明目录是启动事实，版本库负责在内容变化时追加、导入、改属主、恢复文件，修订号只在 `skill_versions` 里按技能名递增。SQL 文件写明这张表只用于备份和恢复，启动不读。

这些注释没有把技能描述成可执行程序，也没有描述自动从对话里蒸馏新技能。代码里没有 `skill_manage`，没有 draft / promote / disable，也没有在 `build_runtime` 里按问题挑一部分技能。`freeze` 把当前调用者能看见的技能全部放进同一份快照。

### 和同类别实现为什么选它

同仓库里的工具是 `agent/core/tools/base.py` 的 `Tool`：类属性提供 `name`、`description`、`parameters`，`execute` 做具体操作，`to_openai_schema` 变成发给模型的 function schema。`agent/core/tools/registry.py` 的 `ToolRegistry` 只保存被 `register` 进去的工具实例。`build_runtime` 逐个 `register` 计算器、文件、搜索、bash、`UseSkillTool` 和 `ScheduleTool`；记忆工具在 `use_memory` 为真时再注册。工具不扫目录，也不从 `skill_versions` 加载。

技能文件不进入这份注册表。每个 `SKILL.md` 没有自己的 `Tool` 子类，也没有单独的 `tools.register`。`ToolRegistry` 里与技能相关的名字只有 `use_skill`。`UseSkillTool.execute` 不执行技能里的步骤，只把冻结正文放进 `ToolCallResult.output.text`。步骤要由模型在读到工具结果之后自己遵守。`skill_tool.py` 把这样做的理由写成：复用工具调用的整条链路，循环不必为技能另开分支。摘要与正文拆开的理由写在注册表和包注释里：快照对模型展示名字和描述，完整说明留到 `use_skill`。代码和注释里没有另作说明「曾经计划把每个技能再注册成一个普通工具，然后放弃」。

两套可见性也分开。`ToolHandler.freeze` 把当前 toolset 里已注册的工具收成 `ToolSnapshot`，没有按 `user_id` 过滤。`ToolRegistry.get_schemas` 同样返回全部已注册 schema，只用于环境快照，不进主上下文。`SkillRegistry.freeze` 按 `Skill.visible_to` 决定哪些名字和描述进入本轮摘要，哪些正文允许被 `use_skill` 取走。

`UseSkillTool` 解决的是模型如何在本轮快照范围内取到一份技能说明，并把这次加载塞进现有的工具调用结果。它不负责扫目录、不负责备份、不负责把技能注册成多个工具。

`SkillRepository` 解决的是文件备份和文件变更：哈希变化时追加 `skill_versions`，以及 `import_skill` / `assign_user` / `restore` 对 `SKILL.md` 的写入。它不实现 `freeze`，不渲染摘要，也不把正文交给模型。`build_runtime` 用它做完 `record` 就丢掉实例。action 装配参数名叫 `skill_repository`，实际对象是 `SkillRegistry`，供 `resource_for` 在没有本轮快照时用 `SkillRegistry.get` 取当前正文哈希。那条回退不读取 `skill_versions`。

因此技能模块保持「目录里的说明 + 一个加载工具 + 一张只追加的备份表」。工具模块保持「启动时注册的可执行对象」。代码和注释里没有另作说明要让技能仓库代替工具注册表，或让 `use_skill` 代替版本库。
