# Markdown 文档登记与版本历史

`memory_documents` 记录已加载文件的位置、类型、归属和指纹，不保存正文。`memory_document_versions` 按文档保存完整内容历史，Policy、Project、User 文档均适用。

## memory_documents

| 字段 | 用途 |
| --- | --- |
| document_id | 稳定文档标识，供版本表和 `document:` 引用关联 |
| scope_key | 文档归属范围，隔离租户、项目及同名用户 |
| user_id | 用户文档所属用户；共享 Policy/Project 文档为空 |
| type | `compliance_rule`、`project_rule`、`long_term_fact` |
| path | Markdown 文件位置 |
| content_hash | 最近登记的有效内容 SHA-256 |
| last_loaded_at | 最近登记加载时间，UTC Unix 毫秒 |

`UNIQUE(scope_key, type, path)`。`layer` 与 `type` 的固定对应关系在程序内转换，不重复存储。删除原表的 `organization_id`、`tenant_id`、`project_id`、`created_at`、`updated_at`；隔离查询使用 `scope_key`。具体每轮读取操作及执行时正文快照保存在关联的 `memory_runs` 中。

## memory_document_versions

| 字段 | 用途 |
| --- | --- |
| document_id | 外键关联 `memory_documents.document_id` |
| revision | 当前文档内递增的版本号 |
| content | 该版本完整正文 |
| content_hash | 该版本正文 SHA-256 |
| actor | 版本来源或修改者，如 `human`、`model`、`system` |
| reason | 外部编辑、模型修改、恢复等原因 |
| source_ref | 修改依据的消息等来源引用；可空 |
| created_at | 该版本记录时间，UTC Unix 毫秒 |

主键为 `(document_id, revision)`。版本不再重复存储用户、类型、路径或 scope。重复读取相同内容只更新登记，不增加版本；正文改变后追加版本。回到曾出现过的正文也记录为新版本。

`MarkdownDocuments.read(persist=True)` 登记文件并保存有效内容版本；`persist=False` 只读，不修改两张表。个人手册仍通过同一个文档 ID 读取和恢复，保留原来的 `manual:{revision}` 接口、哈希冲突检查、无效文件回退及文件/事务失败恢复。只读配置路径仍不允许通过模型工具编辑。

## 迁移

`020_canonical_field_names` 将登记表主键 `id` 统一为 `document_id`，与版本表和接口字段保持一致。其余字段与 ID 值不变，完整规则见 [数据字段命名](field-naming.md)。

`019_memory_documents` 将 `context_documents` 转为 `memory_documents`，保留文档 ID。旧版本按 scope 关联原来的个人 `MEMORY.md`，保留修订号、正文、哈希、修改者、原因、来源及时间。

旧编辑入口可能只记版本而未登记路径。此类历史保留在一个 `path=NULL` 的文档下，下次读取该用户手册时绑定真实路径，不推测自定义根目录。若旧登记存在多个无法区分的手册路径，迁移报错并整体回滚，不随意归属或丢弃历史。旧 Policy/Project 正文未保存过的历史无法补造，从后续实际加载开始记录。

迁移及版本写入均使用事务；已有迁移文件与校验和保持不变。观察页从数据库目录取得新表名、字段说明和类型筛选。
