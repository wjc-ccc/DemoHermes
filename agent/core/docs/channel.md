# Channel

Channel 把各入口的原始载荷收成 `InboundEvent`，再把 `OutboundReply` 交回对应入口。契约在 `agent/types/channel.py`：`SessionSource`、`InboundEvent`、`OutboundReply`。实现在 `agent/core/channel/`。Gateway 只保存 `dict[str, BaseChannel]`，按 `source.channel` 路由，不解析飞书、QQ、微信、终端或 HTTP JSON。

## 1. 这个模块怎么做

### 数据怎么流动

平台或调用方先把载荷变成 plain dict 或字符串。三个长连接渠道走 `BaseChannel.ingest`：`message_count` 加一，`should_accept` 拒绝的直接返回，带附件的经 `submit_inbound_work` 进线程池，其余在当前线程调用 `_send_parsed`。`_send_parsed` 调用 `parse_to_InboundEvent`，再 `send_gateway`。`send_gateway` 在 `_stop_event` 已置位时直接返回；`_gateway` 为空时 `error_count` 加一并抛 `RuntimeError`；否则调用 `Gateway.submit`，然后 `inbound_event_count` 加一。`Gateway.submit` 只做 `MessageBus.publish_inbound`。

CLI 和 Frontier 不调用 `ingest`，也不调用 `send_gateway`。`agent/main.py` 的 `_run_cli` 对每一行非空输入调用 `CliChannel.parse_to_InboundEvent`，再 `Gateway.ask`。`agent/core/gateway/http_api.py` 的 `_handle_chat` 把 `POST /api/chat` 的 JSON 交给 `FrontierChannel.parse_to_InboundEvent`，空 `text` 回 400，否则 `Gateway.ask`；`_handle_reset` 把 body 改成 `text="/new"` 后同样 `ask`。`Gateway.ask` 写入 `metadata["correlation_id"]` 后仍走 `submit`，默认最多等 `GatewayConfig.ask_timeout`（120 秒）。

出站在 `Gateway._outbound_dispatch_loop`。有 `correlation_id` 时先唤醒 `ask` 的等待者。`reply.text.strip()` 等于 `agent/core/prompt/wake.py` 的 `silent_reply`（`"[NO_NOTIFY]"`）时不再投递。否则用 `reply.source.channel` 取已注册渠道，调用 `deliver_to_OutboundEvent`，成功则 `outbound_event_count` 加一，并发布 `LoopEvent(type="outbound_reply")`。找不到渠道只打日志。投递抛异常时 `error_count` 加一。

`Gateway._process_inbound` 用 `build_session_key(event.source)` 分会话，斜杠命令在 Gateway 内短路，其余调用 `AgentLoop.run_turn`。`channel_prompt` 作为 `ephemeral_prompt` 传入，`agent/core/building_messages.py` 的 `build_user_message` 不把它写入 `Message`。`event.content` 原样进入用户消息的 `content`。有 `memory_context` 时 Gateway 会先按 `event.source` 冻结一次快照；`event.metadata["toolset"]` 会变成 `AssemblyPolicy`。这两处是 Gateway 边界，Channel 不调用 perception、memory、action。

另外两条入站不经过任何一个 Channel 的 `parse_to_InboundEvent`。`agent/core/cron/scheduler.py` 的 `CronScheduler._submit` 自己构造 `InboundEvent` 并 `Gateway.submit`，`thread_id` 写成 cron 或 mail 前缀，`reply_to_message_id` 置空；出站仍按原 `session_key` 里的 `source.channel` 找已注册渠道的 `deliver_to_OutboundEvent`。`Gateway.run_plan` 自己构造 `InboundEvent` 并直接调用 `_run_turn`，不进 MessageBus，因此也不调用 `deliver_to_OutboundEvent`。`scripts/probe_real_agent.py` 在脚本内部定义了 `name="test"` 的 `BaseChannel` 子类，不在 `PLATFORM_CHANNELS` 里，也不由 `main` 注册。

五个 `parse_to_InboundEvent` 填入的字段如下。`SessionSource.thread_id`、`SessionSource.metadata`、`InboundEvent.metadata` 都保持默认空值。`chat_type` 契约允许 `dm`、`group`、`thread`，这五个 parse 只写出 `dm` 或 `group`。

`CliChannel.parse_to_InboundEvent`（`agent/core/channel/channel_cli.py`）：`text` 为去掉首尾空白的输入；`source.channel="cli"`，`chat_id="local"`，`chat_type="dm"`，`user_id="local"`；`channel_prompt` 为「当前通道：本地终端 CLI。回答简洁即可。」

`FrontierChannel.parse_to_InboundEvent`（`agent/core/channel/channel_frontier.py`）：`text` 取 `raw["text"]` 并 strip；`build_source` 固定 `channel="frontier"`、`chat_type="dm"`，`chat_id` 缺省 `"web"`，`user_id` 缺省 `"web-user"`；`channel_prompt` 为「当前通道：Web 可视化前端。回答可使用 Markdown 格式。」只读取这三个键。

`FeishuChannel`（`agent/core/channel/channel_feishu.py`）：WebSocket 回调 `_on_message` 调用 `event_to_raw`。`p2p` 写成 `dm`，其他 `chat_type` 写成 `group`。`text` 类型取 JSON 里的 `text`；`image` / `file` 的正文为空；其余类型写成 `[暂不支持的消息类型: …]`。`parse_to_InboundEvent` 按 mention 的 `key` 从正文删掉 @ 占位，再按需下载一个附件。`source` 使用 `chat_id`、上面的 `chat_type`、发送者 `open_id` 作为 `user_id`，`reply_to_message_id` 为 `message_id`。`channel_prompt` 取类属性 `prompts["dm"]` 或 `prompts["group"]`。

`QQChannel`（`agent/core/channel/channel_qq.py`）：Dispatch 里只有 `C2C_MESSAGE_CREATE` 映射 `dm`、`GROUP_AT_MESSAGE_CREATE` 映射 `group`，经 `_message_to_raw` 后 `ingest`。私聊的 `chat_id` 和 `user_id` 都是 `author.user_openid`；群的 `chat_id` 是 `group_openid`，`user_id` 是 `author.member_openid`。parse 用 `_MENTION_RE`（`<@!\S+>`）去掉正文里的 mention，再逐项处理 `attachments`。`reply_to_message_id` 为消息 `id`。`channel_prompt` 同样来自 `prompts`。

`WechatChannel`（`agent/core/channel/channel_wechat.py`）：长轮询得到的每条 message 经 `_message_to_raw`。没有 `from_user_id`，或既没有文本也没有图片/文件时返回 `None`，不 `ingest`。有 `room_id` 或 `chat_room_id` 则 `group`，会话 id 用房间号；否则 `dm`，会话 id 用发送者。`user_id` 始终是发送者。`item_list` 里 `type==1` 为文本，`type==2` 为图片，`type==4` 为文件，其他 type 忽略。`context_token` 在进 `ingest` 之前按 `chat_id` 记入内存，不放进 `InboundEvent`。`reply_to_message_id` 为 `message_id`。`channel_prompt` 来自 `prompts`。

出站字段只用 `OutboundReply.text` 和 `source`。飞书优先 `im.v1.message.reply`（`reply_to_message_id`），失败或没有该 id 时用 `receive_id_type="chat_id"` 调用 `message.create`，正文是 `{"text": reply.text}`。QQ 私聊 `POST /v2/users/{chat_id}/messages`，群 `POST /v2/groups/{chat_id}/messages`，body 为 `content`、`msg_type=0`，有 `reply_to_message_id` 时加 `msg_id`；返回 `code` 不是 `None` 或 `0` 就抛异常。微信 `POST ilink/bot/sendmessage`，按 `MAX_TEXT_CHUNK`（2000）切片，每片带 `context_token`（该 `chat_id` 没有则不带）；`ret` 或 `errcode` 非 0 就抛异常。CLI 的 `deliver_to_OutboundEvent` 函数体是 `pass`，终端打印的是 `ask` 的返回值。Frontier 的 deliver 只在 `reply.metadata["error"]` 时把 `error_count` 加一并打 warning，否则把 `reply.text` 前 80 字打 info；HTTP 响应体来自 `ask` 的返回值。

### 内部逻辑和组成部分

`agent/core/channel/__init__.py` 导出 `BaseChannel`、`CliChannel`、`FrontierChannel`、`FeishuChannel`、`QQChannel`、`WechatChannel`、`autostart_channels`。

`BaseChannel`（`agent/core/channel/baseChannel.py`）规定子类实现 `start`、`parse_to_InboundEvent`、`deliver_to_OutboundEvent`。共用状态是 `config`、`status`、`_gateway`、`_stop_event`、`_worker`、`_http`、`_dedup`、`_inbound_pool`、`_inbound_slots`。`status` 的键是 `start`、`connected`、`message_count`、`inbound_event_count`、`outbound_event_count`、`error_count`，初值除计数字段为 0 外都是 `False`。`Gateway.status` 把每个渠道的这份 dict 放进 `"channels"`，`GET /api/status` 原样返回。类属性 `name`、`label`、`env_map`、`optional_env_map`、`deps`、`install_hint`、`_http_timeout`（默认 15 秒）供注册表和 HTTP 客户端使用。CLI 与 Frontier 不覆盖 `env_map`，因此是空 dict。

`should_accept` 默认调用 `TTLDedup.is_dup(str(raw.get("message_id", "")))`。只有飞书覆盖它：先调用 `super()`，再在 `chat_type=="group"` 且 `require_mention` 且 `_bot_open_id` 非空时，要求 `mentions` 里有该 open_id。水合失败时 `_bot_open_id` 保持空，这段过滤不生效；`_hydrate_bot_identity` 的日志写明此时群消息会放行。QQ 和微信不覆盖 `should_accept`。

`TTLDedup`（`agent/core/channel/dedup.py`）默认 `ttl=300.0`、`maxsize=1000`，用锁保护 `_seen`。空 key 直接返回 `False`，不记录。命中且未过期返回 `True`。插入后长度超过 `maxsize` 时，按时间删掉最旧的 `maxsize // 5` 条。只活在进程内存里。

`_has_media` 默认 `False`。飞书在 `message_type` 为 `image` 或 `file` 时为真。QQ 在 `attachments` 非空时为真。微信在 `media_items` 非空时为真。`submit_inbound_work` 用容量 32 的 `BoundedSemaphore` 和最多 2 个线程的池，线程名前缀 `{name}-media`。槽位拿不到时在调用线程同步执行。`_stop_event` 已置位时这次调用直接返回。`stop` 对池执行 `shutdown(wait=False, cancel_futures=True)`。

`_collect_attachments` 逐项调用 `load`。返回 `ContentPart` 就放进 `content`；返回 `str` 就接到正文。异常时 `error_count` 加一，正文追加 `[附件读取失败: {exc}]`。

`_http_client` 懒创建 `httpx.Client`。微信把 `_http_timeout` 设为 `None`，超时由每次请求自己传。`stop` 会关掉这个 client。飞书下载走 lark SDK，不经过 `download_media`。

`agent/core/channel/media.py` 提供 `save_media_bytes` 和 `download_media`。后者只接受 `https`，主机必须等于允许域名或以其 `.{domain}` 结尾，`follow_redirects=False`，`Content-Length` 和实际字节都不得超过 `MediaConfig.max_bytes`（20 MiB）。QQ 的允许域名是 `qq.com`、`qq.com.cn`、`gtimg.cn`、`qpic.cn`；以 `//` 开头的 URL 会补成 `https:`。微信的允许域名是 `weixin.qq.com`、`weixin.com`、`qq.com`、`qpic.cn`、`qlogo.cn`。QQ 对 `audio/`、`video/` 不下载，返回 `[暂不支持音视频附件: …]`。微信图片和文件若带 `aeskey` 或 `aes_key`，用 AES-128-ECB 解密并检查 PKCS7 填充；密钥来自 16 字节或可还原成 16 字节的 hex/base64。

`agent/core/channel/registry.py` 的 `PLATFORM_CHANNELS` 只有 `FeishuChannel`、`QQChannel`、`WechatChannel`。`resolve_channel_credentials` 按 `env_map` 读环境变量，缺任一必需项返回 `None`；`optional_env_map` 有值才写入。`deps_available` 对 `deps` 做 `importlib.import_module`。`load_channel_config` 读 `CHANNEL_CONFIG`。`autostart_channels` 对每个类取 JSON 里同名节：`enable is False` 跳过；凭据为 `None` 且该节 `enable is True` 时 warning 跳过，否则 debug 跳过；依赖不可导入则 warning 跳过；构造、`register_channel`、`start` 任一失败则 `stop`，已注册的再 `unregister_channel`，然后继续下一个。成功启动的实例放进返回列表。构造参数是 `{**section, **credentials}`，同名键以环境变量为准。

当前 `agent/core/channel/registry.json` 是：`feishu.domain="feishu"`、`feishu.require_mention=true`，`qq` 和 `wechat` 为空对象。没有 `enable` 键，因此不会因 `enable: false` 被跳过。飞书 `env_map` 是 `app_id→FEISHU_APP_ID`、`app_secret→FEISHU_APP_SECRET`，`deps=("lark_oapi",)`。`domain` 来自配置，缺省 `feishu`；`start` 里 `domain=="lark"` 时用 `lark.LARK_DOMAIN`，否则 `lark.FEISHU_DOMAIN`。`require_mention` 经 `bool(...)` 读取，缺省 `True`。`bot_open_id` 可从配置读入，当前 JSON 没有这一项，于是 `start` 调 `/open-apis/bot/v3/info` 水合；失败不阻止启动。QQ 的 `env_map` 是 `app_id→QQ_APP_ID`、`client_secret→QQ_CLIENT_SECRET`，`deps=("httpx", "websockets.sync.client")`。微信的 `env_map` 是 `token→WEIXIN_TOKEN`，`optional_env_map` 是 `account_id→WEIXIN_ACCOUNT_ID`、`base_url→WEIXIN_BASE_URL`，`deps=("httpx", "cryptography")`。`base_url` 缺省 `https://ilinkai.weixin.qq.com`。`cdn_base_url` 只从配置 dict 读，缺省 `https://novac2c.cdn.weixin.qq.com/c2c`，不在 `optional_env_map` 里。`account_id` 只出现在启动日志里，协议请求不使用它。

飞书 `start` 建 REST client 和 `lark_oapi.ws.Client`，只注册 `register_p2_im_message_receive_v1`，线程名 `feishu-ws`。`stop` 经 `_close_connection` 依次尝试调用 ws 的 `stop` 或 `_disconnect`。QQ `start` 起线程 `qq-ws`：取 token、取 gateway URL、收 Hello、有 `session_id` 且 `_last_seq` 时发 op6 Resume，否则 op2 Identify，`intents` 为 `1 << 25`。注释写明只订阅群聊 @ 与单聊，不订阅频道消息。op0 的 READY 记下 `session_id` 并把 `connected` 置真；op7 或 op9 触发重连，op9 且不可恢复时清空 `session_id`。心跳是未保存句柄的 daemon 线程 `qq-heartbeat`。断线按 `QQConfig.reconnect_backoff`（2、5、10、30、60 秒）退避，最多 `QQConfig.max_reconnect_attempts`（100）。close code `4914` 或 `4915` 停止重连；`4004` 清空内存 token。微信 `start` 起线程 `wechat-poll`，`POST ilink/bot/getupdates`，超时 `WechatConfig.poll_timeout`（40 秒）。`errcode` 或 `ret` 为 `-14` 时睡眠 `WechatConfig.session_expired_sleep`（600 秒）。其他轮询异常连续少于 3 次等 2 秒，否则等 30 秒。每个 POST 都带 `base_info.channel_version`（`CHANNEL_VERSION`，`"2.2.0"`）和 `Authorization: Bearer {token}`。

CLI 和 Frontier 的 `start` 只把 `status["start"]` 和 `status["connected"]` 设为 `True`，不起线程。

`Gateway.register_channel` 把实例放进 `_channels[channel.name]` 并 `bind_gateway`。`bind_gateway` 保存 gateway 并 `clear` 停止事件。`unregister_channel` 弹出并 `unbind_gateway`（置位停止事件、清空 `_gateway`）。同名再次注册会覆盖字典项；代码没有先 unbind 旧实例。`Gateway.stop` 对当时注册表里的每个渠道调用 `stop`。

### 什么时候被加载

`agent/core/provider.py` 在 import 时计算 `CHANNEL_CONFIG`：环境变量 `CHANNEL_CONFIG` 指向的路径存在就用它，否则用 `agent/core/channel/registry.json`。这只是路径字符串，还不会实例化渠道。

`agent/core/runtime.py` 顶层 import `FrontierChannel`。`build_runtime` 在返回前执行 `gateway.register_channel(FrontierChannel())`，不调用它的 `start`。因此任何 `build_runtime` 都会注册 Frontier，包括 `--cli`。`build_runtime` 不调用 `autostart_channels`。

`agent/main.py` 顶层 import `CliChannel` 和 `autostart_channels`。后者所在的 `registry.py` 顶层 import 飞书、QQ、微信三个类，所以走 `main` 时这三个模块会在进程启动时被 import，但不等于已经 `start`。

HTTP 模式 `_run_http` 的顺序是：`build_runtime`（Frontier 已注册）、`runtime.start`（其中 `Gateway.start` 只拉起入站/出站调度线程，不调用渠道 `start`）、`autostart_channels(gateway)`、再对 `get_channel("frontier")` 调用 `start`。CLI 模式 `_run_cli` 的顺序是：`build_runtime`、再 `register_channel(CliChannel())`、`runtime.start`、`autostart_channels`、`cli.start()`。两种模式都会尝试自动启动飞书、QQ、微信。CLI 模式下 Frontier 留在注册表里，但它的 `start` 不会被调用。

`agent/core/gateway/http_api.py` 在调试接口里调用 `FrontierChannel.build_source`：`_handle_debug_session`、`_handle_debug_sessions`、`_handle_debug_context`。这三处只拿 `SessionSource` 去拼 `session_key` 或 memory scope，不 parse 聊天正文，也不 `start` 渠道。

`agent/core/model/media_messages.py` 在准备模型请求时 import `agent.core.channel.media`。`agent/core/mail/netease.py` 的 `_parse` 直接调用 `save_media_bytes(..., channel="mail")`。这两处加载的是附件函数，不是五个 Channel 类。

没有代码在运行中重新 import 渠道模块，也没有监听 `registry.json` 或 `.env` 变更后再注册。

### 什么时候更新

配置不在运行期更新。`load_channel_config` 只在一次 `autostart_channels` 里读 JSON。`resolve_channel_credentials` 只在那一次读环境变量。进程起来之后改 `registry.json` 或凭据，已启动的实例看不到。代码和注释里没有热加载。

运行期会变的是进程内状态和两个文件路径，文件细节在第 2 节。

`status` 随调用更新，不写盘。`ingest` 增加 `message_count`，被去重或准入拒绝的也算。`send_gateway` 成功后增加 `inbound_event_count`。CLI 和 Frontier 的普通对话不调用 `ingest`，也不调用 `send_gateway`，所以 `message_count` 和 `inbound_event_count` 不因这两条入口增加。`Gateway._outbound_dispatch_loop` 在 `deliver_to_OutboundEvent` 成功返回后增加 `outbound_event_count`，CLI 的空 deliver 也会被加上。`error_count` 在未绑定就 `send_gateway`、`_send_parsed` 失败、附件 `load` 失败、飞书 `event_to_raw` 失败、微信 `_message_to_raw` 失败、Frontier deliver 看见 `metadata["error"]`、以及 Gateway 投递异常时增加。

`start` 标志：`_start_worker` 先构造 `Thread`，再把 `start` 置 `True`，然后调用 `Thread.start`。这一步失败时改回 `False`。飞书 `_run_ws`、QQ `_run`、微信 `_poll_loop` 退出时置 `False`。`BaseChannel.stop` 置 `False`。CLI 和 Frontier 在自己的 `start` 里置 `True`。

`connected` 标志：CLI 和 Frontier 在 `start` 里置 `True`。飞书在 open_id 水合成功时，以及每条 `_on_message` 进入 `ingest` 前，置 `True`；ws 线程退出时置 `False`。QQ 在 READY 时置 `True`，op7/op9、连接异常和线程退出时置 `False`。微信每次轮询按 `ret==0` 且会话未过期赋值。`stop` 一律置 `False`。

`TTLDedup._seen` 在每次 `should_accept` 时插入、过期删除或超限淘汰。重启后清空。QQ 的 `_token`、`_token_expire_at`、`_session_id`、`_last_seq` 只在内存更新：token 在过期前 60 秒刷新，`expires_in` 缺省按 7200 秒。这些值不写文件，重启后重新 Identify。微信的 `_sync_buf` 和 `_context_tokens` 在轮询线程更新，并按第 2 节的条件写入 `wechat_state.json`。

`Gateway.stop` 或某个渠道自己的 `stop` 置位 `_stop_event`。之后 `send_gateway` 和 `submit_inbound_work` 直接返回，收包循环在下一轮检查时退出。

## 2. 什么内容落到数据库

### 落了哪些内容、字段是什么

`agent/core/channel/` 下的 Python 没有 `sqlite3` 导入，也没有 `Database`、`RuntimeStorage` 或 SQL 字符串。Channel 不写 SQLite，也没有自己的表或字段。

会话是否进入 `data/agent.db` 由 Gateway 调用注入的 `store.commit_turn` 决定。Channel 把 `InboundEvent` 交给 `submit` / `ask` 之后就不再持有这段数据。`channel_prompt` 按 `agent/types/channel.py` 的字段说明不写入 `Session.messages`。附件路径如果进入 SQLite，是 Gateway 把 `Message.content` 交给 SessionStore 的结果，列名不在本模块。

Channel 自己的持久化是文件。

附件：`MEDIA_ROOT = ROOT / "data" / "channel" / "media"`。`ROOT` 在 `agent/core/provider.py` 定义为 `Path(__file__).resolve().parents[2]`，即包含 `agent/` 的仓库根目录。`save_media_bytes` 写入 `MEDIA_ROOT / channel / "{uuid.hex}-{安全文件名}"`。文件名先取 basename。`_safe_name` 用 `re.sub(r"[^\w.\-]", "_", ...)` 把 Unicode 单词字符、`.`、`-` 以外的字符换成 `_`，再去掉首尾的 `.` 和 `_`，最长 100。结果为空时改用 `fallback_name` 加上按 MIME 猜的扩展名。空字节和超过 20 MiB 的内容抛 `ValueError`，不落盘。MIME 缺省时按文件名推断，再缺则 `application/octet-stream`；`image/jpg` 改成 `image/jpeg`；`image=True` 且 MIME 不是 `image/*` 时改成 `image/jpeg`。返回的 `ContentPart` 字段是：`type` 为 `image`（MIME 属于 `MediaConfig.image_mimes`：`image/jpeg`、`image/png`、`image/webp`、`image/gif`）或 `file`；`path` 为绝对路径；`file_name`；`mime_type`；`size_bytes` 为字节长度。`text`、`url`、`data` 保持模型默认值。

微信游标：默认路径 `ROOT / "data" / "channel" / "wechat_state.json"`。构造参数 `state_path` 可以换路径，`main` 和 `autostart_channels` 不传，因此生产路径就是这一份，不按 `account_id` 分文件。JSON 两个键：`sync_buf`（字符串）、`context_tokens`（`chat_id` 到 `context_token` 的对象）。

`registry.json` 由本模块读取，不由本模块写。当前文件只有飞书的 `domain`、`require_mention`，以及空的 `qq`、`wechat` 节。密钥不在这个文件里。

`agent/core/mail/netease.py` 的 `_parse` 用同一个 `save_media_bytes`，`channel="mail"`，所以邮件附件会写到 `data/channel/media/mail/`。这不是五个 Channel 类的落盘。

### 什么时候落库、为什么落库

没有 SQLite 写入，因此不存在 Channel 的落库时刻。代码和注释里没有把渠道消息、凭据或去重表写入数据库的路径。去重、QQ token、飞书 open_id、五个渠道的 `status` 都只留在进程里。

附件在 `parse_to_InboundEvent` 调用 `_load_attachment` 且 `save_media_bytes` 成功时写入。时机是 `ingest` 已经通过 `should_accept` 之后；带附件时通常在 `{name}-media` 线程里，32 个槽满了就在收包线程里同步写。飞书每个 image/file 事件最多一个资源 key。QQ 和微信对一条消息里的附件列表逐项写，代码没有另设张数上限。`media.py` 写明模型层读取已缓存图片时用这里的 `MEDIA_ROOT`、`MediaConfig.image_mimes`、`MediaConfig.max_bytes`。`media_messages.py` 写明避免在 Session 中保存 base64，请求前才读缓存文件。失败不写文件，改成正文里的 `[附件读取失败: …]`。

微信状态在 `WechatChannel._poll_once` 里，本轮 `msgs` 非空时调用 `_save_state`。写入前，本线程已经更新 `get_updates_buf` 对应的 `_sync_buf`，并在 `_message_to_raw` 里更新了 `_context_tokens`。注释写明：先拆字段、记下 token、再去重，然后才把带附件的消息交给线程池，因此保存时 token 已经完整；重启不丢游标；出站只读这份最新 token。实现是先写同目录 `.tmp`，再 `replace` 到 `wechat_state.json`。服务端返回的 `msgs` 为空时不调用 `_save_state`。若同时带了新的 `get_updates_buf`，内存里的 `_sync_buf` 已经换掉，文件仍是上一次有消息时的内容。读超时在更新游标之前就返回，内存和文件都不变。保存失败只打 warning，不中断轮询。

### 什么时候被读出来用

Channel 不从 SQLite 读渠道数据。

`load_channel_config` 在 `autostart_channels` 且调用方没有传入 `config` 时读取 `CHANNEL_CONFIG`。读失败返回空 dict，三个平台随后按凭据缺失跳过。飞书用读到的 `domain`、`require_mention` 建连和做群 @ 准入。

`WechatChannel.__init__` 调用 `_load_state`。文件不存在则从空游标和空 token 表开始。JSON 损坏或其他读异常时打 warning，同样从空状态开始。`_sync_buf` 在下一轮 `getupdates` 作为 `get_updates_buf` 发出。`_context_tokens` 在 `deliver_to_OutboundEvent` 按 `reply.source.chat_id` 取出，有值才放进 `sendmessage` 的 `context_token`。Channel 代码不把这个文件用于别的用途。

`save_media_bytes` 返回后，Channel 不再打开该文件。`ContentPart` 随 `InboundEvent.content` 进入 `build_user_message`，留在 `Message.content` 上。用户消息里，`type=="image"` 且带 `path` 的部分，由 `agent/core/perception/perception_engine.py` 的 `PerceptionBuilder._map_message` 抄进模型字典的 `_images`，字段只有 `path`、`mime_type`、`file_name`。`AgentLoop._chat_with_retry` 在调用模型前执行 `prepare_model_messages`。该函数在 `supports_images` 为真时读这些路径：必须位于 `MEDIA_ROOT` 之下，MIME 必须属于 `MediaConfig.image_mimes`，大小不得超过 `MediaConfig.max_bytes`，然后读字节并做成 data URL。不符合或读失败时在文本里追加 `[图片读取失败: …]`。`type="file"` 不会进入 `_images`，这里不读文件字节；可见说明由 `build_user_message` 用 `file_name`、`mime_type`、`size_bytes` 拼进 `content_text`。

## 3. 这个模块为什么出现

### 出现的理由

`BaseChannel` 文件头写明三条边界：平台字段解析只发生在 `parse_to_InboundEvent`；出站平台投递只发生在 `deliver_to_OutboundEvent`；Channel 不碰 Session、Loop 和模型，事件经 `send_gateway` 进入总线。`Gateway` 文件头的数据流与此对应：入站已经是 `InboundEvent`，出站按 `source.channel` 调用 `deliver_to_OutboundEvent`。`MessageBus` 文件头写明各 Channel 只 put，不碰 Session / Loop。

本仓库同时有五种入口，载荷形状不同。终端是一行字符串。Frontier 是 HTTP JSON，同步要回复。飞书是 lark 长连接事件。QQ 是官方网关的 op 帧。微信是 iLink 长轮询的 `msgs`。`agent/types/channel.py` 把过了 Channel 之后的形状固定成 `InboundEvent` 和 `OutboundReply`，Gateway 才能用同一条 `submit` / `ask` / 出站循环处理。`channel_prompt` 单独成字段，是因为类型注释要求它只注入当次调用，不进 `Session.messages`。

`registry.py` 把「是否启动飞书 / QQ / 微信」放在 JSON 开关、环境变量凭据和可导入依赖上，单个渠道失败只跳过自己。注释写明 `registry.json` 放开关和非敏感配置，密钥只放环境变量。CLI 和 Frontier 不进这张表：前者由 `_run_cli` 注册，后者由 `build_runtime` 注册。代码和注释里没有另作说明的产品动机；上面这些分工都能在类型、类边界和调用点上直接看到。

各文件头写着「Hermes … 的精简移植」。本仓库没有另一份 Hermes 实现可对照，因此这里不比较外部框架。

### 和同类别实现为什么选它

CLI、Frontier、飞书、QQ、微信同时留在仓库里。运行时按入口、`enable`、凭据和依赖决定注册哪几个。Gateway 只依赖 `BaseChannel`：`agent/core/gateway/gateway.py` import 的是这个基类，不 import `lark_oapi`，文件里也没有 QQ 的 `TOKEN_URL` / `GATEWAY_URL` 或微信的 `EP_GET_UPDATES`。`register_channel`、`submit`、`ask` 和 `_outbound_dispatch_loop` 只处理 `InboundEvent` 与 `OutboundReply`。平台帧留在各子类的 `event_to_raw`、`_message_to_raw` 和 `deliver_to_OutboundEvent`。这是「协议放在 Channel、不放进 Gateway」在本仓库里的结构证据。

五个类共用同一套 DTO，差别在谁注册、用什么连接、入站走 `send_gateway` 还是 `ask`。

CLI 没有平台连接。只有 `_run_cli` 注册它。`channel_cli.py` 写明 `deliver_to_OutboundEvent` 不做事，避免和调用方打印重复；`main.py` 写明终端打印的是 `ask` 的返回值。固定会话是 `cli` / `local` / `local`。

Frontier 也没有平台连接。`build_runtime` 无条件 `register_channel(FrontierChannel())`。代码和注释里没有说明为什么不放在 `_run_http`。能看到的调用是：`_run_http` 再对它 `start`，`_handle_chat` 和 `_handle_reset` 用 `get_channel("frontier")` 做 `parse_to_InboundEvent` 然后 `ask`。`--cli` 因此也会注册一个没有调用 `start` 的 Frontier。`channel_frontier.py` 写明 HTTP 已经用 `ask` 把回复带回，deliver 只打日志。`chat_type` 固定 `dm`，`chat_id` 缺省 `web`，`user_id` 缺省 `web-user`。

`PLATFORM_CHANNELS` 只有飞书、QQ、微信。`autostart_channels` 在未 `enable: false`、必需环境变量齐全、依赖可导入时 `register_channel` 并 `start`。三者的 `start` 都经 `_start_worker` 起收包线程，入站经 `ingest` 到 `send_gateway`。`__init__.py` 写明 CLI 与 Frontier 不走这张注册表。空 `env_map` 不会让 `resolve_channel_credentials` 返回 `None`，没有必需项时它返回空 dict；代码没有把「空 env_map 会被跳过」写成它们留在注册表外的原因。

飞书只注册 `im.message.receive_v1`，群和私聊进入同一个 `_on_message`，群 @ 放在覆盖后的 `should_accept`。QQ 的注释写明 `intents` 只覆盖单聊和群 @，代码只 `ingest` 这两种 Dispatch，`should_accept` 保持基类的 `message_id` 去重；`session_id` 和 `_last_seq` 不写文件。微信注释写明 `context_token` 与 `get_updates_buf` 重启后还要使用，所以写入 `wechat_state.json`，出站按 `chat_id` 读取。三者的 `deliver_to_OutboundEvent` 都只发送文字；图片和文件只在入站调用 `save_media_bytes`。
