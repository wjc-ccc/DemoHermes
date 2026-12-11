# Mail

`agent/core/mail` 是用户级的网易邮箱能力：一个用户（渠道 + 渠道用户 id 决定的个人 scope）绑定自己的邮箱，新邮件只提醒回这个联系方式。账号不在 `.env`，也不在渠道配置 `registry.json`，而在该用户目录的 `mail.json`。包里没有线程；拉信由 cron 的邮件任务到点时触发。

## 1. 这个模块怎么做

### 文件

- `netease.py`：`NeteaseMailbox` 用标准库 `imaplib`，不依赖 MCP。`verify()` 登录并只读打开收件箱，返回 `MailboxStatus(uidvalidity, last_uid, count)`。`fetch_new(state_path)` 按游标增量拉取。`start_cursor(state_path, status)` 把游标定在 `status.last_uid`。
- `account.py`：`MailAccount`（`address`、`auth_code`、`host`、`bound_at`）与 `mail.json` 的读写；`netease_host` 只接受 `163.com`、`126.com`、`yeah.net`，host 为 `imap.{域名}`；`is_bound(directory)`；`poll_new_mail(directory)`，未绑定返回 `None`。
- `bind_tool.py`：`BindMailboxTool`，工具名 `bind_mailbox`。

### 绑定

模型调用 `bind_mailbox(address, auth_code, every_minutes?)`。`execute` 只用 `context.memory_scope` 和 `context.session_key`，不能替别人绑定。拒绝条件：

- scope 为空或没有 `user_id`（群聊）
- `parse_session_key` 还原失败
- 渠道属于 `CronConfig.no_push_channels`（`frontier`、`cli`）
- 地址不是网易域名，或授权码为空，或 `every_minutes < 1`
- `verify()` 抛错（登录失败、`SELECT` 被拒、网络错误）

验证通过后依次：`ensure_scope_dir(jobs.root, scope)`；写 `mail.json`；用 `verify` 的结果写 `mail_state.json`；本用户没有 `kind=="mail"` 的任务时补一条（`every_minutes` 默认 30，`session_key` 为当前会话）；`publish` 不为空时，向当前会话来源（清空 `reply_to_message_id`）发一条 `OutboundReply`，说明哪个网易邮箱已验证并绑定、收件箱封数和检查间隔。工具结果和确认消息都不含授权码。重复绑定会覆盖 `mail.json` 并重定游标，不新增任务。

`publish` 在 `build_runtime` 里于 Gateway 建好后挂上：`bind_mailbox.publish = gateway.bus.publish_outbound`。这条出站走 Gateway 的出站循环，按 `source.channel` 交给对应渠道。

### 拉信

`build_runtime` 把 `poll_new_mail` 作为 `fetch_mail` 交给 `CronScheduler`，把 `is_bound` 交给 `ScheduleTool`。邮件任务到点时，`CronScheduler._fire` 用任务所在用户目录调用 `poll_new_mail`：读 `mail.json`，构造 `NeteaseMailbox`，`fetch_new(directory / "mail_state.json")`。每封新邮件由 cron 提交一轮 `toolset=notify` 的新会话，回复按任务的 `session_key` 回到绑定时的会话，见 [cron.md](cron.md)。

`fetch_new` 的连接步骤是 `login`、`xatom("ID", _IMAP_ID)`、`select("INBOX", readonly=True)`、`UID SEARCH`、对每封 `UID FETCH (BODY.PEEK[])`。163 登录后必须先发 IMAP ID，否则 `SELECT` 会被拒为 Unsafe Login。`BODY.PEEK` 不把邮件标成已读。

增量规则：状态缺 `uidvalidity` 或与服务器不同时，取当前最大 UID 写入状态并返回空列表，不提交旧邮件。之后搜索 `UID {last_uid + 1}:*`，丢掉不大于 `last_uid` 的 UID（没有新邮件时该搜索仍可能返回最大 UID），按升序截到 `MailConfig.mails_per_poll`（20）。这批非空就把 `last_uid` 写成最后一个，包括解析失败被跳过的。正文取 `plain` 优先、`html` 去标签，截到 `MailConfig.body_chars`（4000）。附件经 `save_media_bytes(..., channel="mail")` 落到 `data/channel/media/mail/`。

绑定时就定游标，是为了让绑定之后到达的邮件都能提醒。只靠 `fetch_new` 的首次分支时，绑定到第一次检查之间到达的邮件会被当成旧邮件跳过。

## 2. 落盘

不读写 SQLite。用户目录 `data_root/users/{storage_key}/` 下：

- `mail.json`：`MailAccount.model_dump(mode="json")`，键为 `address`、`auth_code`、`host`、`bound_at`。只由 `bind_mailbox` 写入，先写 `.json.tmp` 再替换。
- `mail_state.json`：`uidvalidity`、`last_uid`。由 `start_cursor`（绑定时）和 `fetch_new`（游标重置或拉到新邮件时）写入。

`data/` 在 `.gitignore` 里，授权码不进仓库。授权码会出现在用户消息和那次工具调用的参数里，因此留在该会话的历史中。没有解绑；删掉邮件任务只停止检查，`mail.json` 仍在。

## 3. 为什么这样划分

邮箱属于用户，不属于机器人。渠道配置描述机器人怎么连平台，同一个机器人服务很多用户；同一个人在飞书、QQ、微信上是不同的 scope，各自的邮箱提醒只应回到各自的联系方式。所以账号跟着 `storage_key` 放在用户目录，与任务、记忆同一归属。

依赖只有一个方向：`mail` 用 `cron.jobs` 补邮件任务、用 `CronConfig.no_push_channels` 判断渠道；`cron` 不 import `mail`，拉信函数和绑定检查由 `runtime.py` 注入。
