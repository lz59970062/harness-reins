# Reins Bridge：把会话接到聊天软件

状态：第 1 版，2026-11-30，维护者已确认第 12 节。消息记录、准入、限额和投递沿用 [link-protocol.md](link-protocol.md)，跨机器的邮箱和搬运方式见其第 9 节，本文只写新增和不同的部分。

## 1. 目标

你在手机上用 Telegram 给一个机器人发消息，它就送到绑定的 Agent 会话；会话关着就把它拉起来。会话也能主动把汇总、进度发到你的 Telegram，例如一个“秘书”会话定时汇报大家的工作。

**包含：**

- 一个 Telegram 机器人对应一个 bridge，每个 bridge 绑定一个会话；可以配多个 bridge
- 收：机器人收到的文字消息变成一条普通 `[reins-msg]`，投递和唤醒规则与本机消息相同
- 发：会话用 `reins send me@<bridge>` 或 `reins reply` 发到 Telegram
- 所有 Harness 都能用：Claude Code、Codex、Pi、Antigravity、DeepSeek Harness
- 断线和配置错误用大白话报告原因和处理办法（沿用跨机器的诊断方式）

**不包含（第 1 版）：**

- 语音、视频、贴纸；群聊；多人共用一个机器人
- 一个机器人路由到多个会话（让秘书会话用 `reins send` 转给别人）
- Webhook：它需要监听端口，Reins 不监听任何端口
- 其他平台（飞书、Slack、邮件）：接口按第 9 节留好，以后单独加

## 2. 已定方向

1. **通信放在 Reins 这一层，不依赖 Harness 自己的 channel。** Claude Code 的 channel 只有 Claude 能用，要在启动时带 `--channels`，会话关掉就没人在听。Reins 的守护进程一直在，会话关着也能收下消息并把会话拉起。
2. **一个机器人 = 一个 bridge = 一个会话。** 在 Telegram 里，你给哪个机器人发，就到哪个 Agent，不需要路由命令和“当前在跟谁说话”的状态。
3. **只出站。** 用 Telegram 的长轮询（`getUpdates`）收消息，用 `sendMessage` 发消息，都是本机主动发起的 HTTPS 请求。
4. **地址沿用 `名字@机器`。** bridge 的名字和配对机器的别名在同一个命名空间里，不能重名。一个 bridge 只有一个收件人，名字在初始化时定下（默认 `me`），地址就是 `me@<bridge>`。
5. **只认配对过的那个聊天。** 任何人都能给机器人发消息，配对时由你在 Telegram 里发一次配对码，Reins 只记下这个聊天和这个用户。

## 3. 命令

只新增一组：

```bash
reins bridge telegram --name secretary --token-file ~/secrets/tg-secretary --to secretary
reins bridge list
reins bridge remove secretary
```

- `--name`：bridge 的名字，也是地址里的“机器”部分（`me@secretary`）。默认 `telegram`。
- `--token-file`：BotFather 给的令牌所在的文件。Reins 只记路径，令牌不复制、不打印。
- `--to`：绑定的会话名，必须已经用 `reins session register` 登记过。
- `--as`：你在 Reins 里的名字，默认 `me`。命令输出和 Telegram 里的配对确认都写明完整地址（例如 `me@secretary`），由你核准；之后会话就用这个地址给你发消息。
- `--wake never`：这个机器人收到的消息不拉起已关闭的会话，只进收件箱。默认和本机消息一样会拉起。
- 对同一个名字再运行一次 `reins bridge telegram`，就是改绑定的会话、名字或 `--wake`，不用重新配对；同一个机器人换了令牌也一样。要换成另一个机器人，先 `reins bridge remove`，再重新建：旧机器人的发件箱、游标和配对都属于它和配对的那个人，不原地改。

发消息：

```bash
reins send me@secretary -m "今日汇总：..."     # 主动发到 Telegram
reins reply <消息ID> -m "收到，在跑了"          # 回复从 Telegram 来的那条，Telegram 里显示为对它的回复
reins send me@secretary me@gpu-watch -m "..."  # 群发同样可用
```

## 4. 配对

1. `reins bridge telegram ...` 先用令牌调一次 `getMe`，确认令牌有效、拿到机器人的用户名；再调 `getWebhookInfo`，机器人挂着 webhook 就报错并说明（webhook 和长轮询不能同时用）。
2. 打印一次性配对码（128 位随机），并提示：“在 Telegram 里给 @机器人 发送：/pair <配对码>，10 分钟内有效”。
3. 这个 bridge 的轮询进程收到 `/pair <配对码>` 后，记下这条消息的 `chat.id` 和 `from.id`，只接受私聊（`chat.type` 为 `private`），回一句“已绑定到会话 secretary，你在 Reins 里的地址是 me@secretary”，配对码作废。
4. 配对之前，以及配对之后来自别的聊天的消息，一律丢弃、不回复，每个陌生聊天每天最多留一条告警（`reins status` 能看到）。

## 5. 收：Telegram → 会话

- **轮询进程 `_bridge-sync`：** 塔台为每个 bridge 保持一个，用 `bridge-<名字>` 锁保证只有一个，和 `_link-sync` 一样由守护进程启动、守护进程退出时自己退出。它调用 `getUpdates`（长轮询 50 秒），把配对聊天的文字消息写进 `link/inbound/<名字>/`，然后才把 `offset` 推进到这条之后，所以崩溃只会重复，不会丢。
- **导入：** 塔台用和 `reins send` 同一个准入函数把它变成一条消息，发给绑定的会话。本地消息 ID 由 bridge 名字和 Telegram 的 `update_id` 生成，重复的更新只算一条。
- **寄件方：** `me@secretary（Telegram，你本人）`。信封标明这条消息来自你配对的 Telegram 聊天，也就是用户本人；正文照旧放在 `details` 文件里，主题和名字照旧校验。
- **唤醒：** 和本机消息一样，会话不在就按它的 Harness 规则拉起；`--wake never` 的 bridge 只进收件箱。
- **对话：** 你在 Telegram 里“回复”机器人发的某条消息，就接在那条消息所在的对话后面；直接发的新消息开一个新对话。来自人的消息 `hop` 总是 0：防止无限对话的 `hop` 是给 Agent 互相回复用的，不该限制你。
- **限额：** 每个 bridge 收进来的消息按“同一发送方每分钟”的限额计（发送方记作 `me@<名字>`），防止有人拿到你的 Telegram 后刷屏。
- **图片和文件（第 1.1 版）：** 照片取最大的尺寸，文件保留原名（只取文件名部分，超过 200 字节时截短、保留扩展名），下载到 `link/attachments/<bridge>/`，权限 0600，再写 inbound；消息的 `refs` 里是它们的路径，正文是说明文字（没有说明时写成 `[photo: photo.jpg]`）。超过 20 MB（机器人能下载的上限）的回一句“文件太大”，不投递。语音、视频、贴纸回一句“暂不支持”。

## 6. 发：会话 → Telegram

- `reins send me@secretary` 经过同样的准入和限额（发送会话每分钟、这对收发每小时），写进 `link/outbox/secretary/`，轮询进程调 `sendMessage` 发出。
- **格式：** 会话发来的正文按富文本消息（`sendRichMessage`，Bot API 10.1）发送，Markdown 原样交给 Telegram 渲染：标题、列表、表格、代码块、公式都能显示。Telegram 不肯渲染的（读不懂的 Markdown、拿不到的图片，返回 400 或 404）就那一段改按纯文本发，消息不会因为格式丢掉；其他错误照常重试。Reins 自己的提示（配对成功、不支持的消息类型）仍按纯文本发。超过 32768 字符上限的自动分成几条，按顺序发。
- **附件（第 1.1 版）：** `reins send`/`reply` 的 `--attach FILE`（可重复，最多 10 个，每个 50 MB）。准入时先检查文件，再复制一份到 `link/attachments/<bridge>/out-<消息ID>/<序号>/`（同名文件互不覆盖），发出的就是发送那一刻的内容。只有附件、没有正文时，`--subject` 作为说明，否则不加说明。正文和每个文件各算一段，每发完一段就记进 outbox 记录；中途失败后重试只发剩下的段。10 MB 以内的 jpg/png/webp 用 `sendPhoto`，其他用 `sendDocument`；1024 字符以内的正文作为第一个文件的说明，更长的先单独发正文。`--attach` 只对 bridge 有效，发给会话或其他机器会被拒绝。附件按消息的保留期清理（按文件夹时间；守护进程停机超过整个保留期这种情况不另作处理）。
- **状态：** Telegram 接受后记为 `published`，并记下它返回的 `message_id`，用于把你的回复接回对话。Telegram 没有已读回执，所以不会有 `acked`。
- **失败：** 网络或代理问题会重试，退避方式和跨机器一样；令牌失效、被你在 Telegram 里屏蔽这类不会自己好的错误，消息记为 `failed`，原因写明。

## 7. 断线和配置错误

沿用跨机器的诊断：`reins send`、`reins bridge list`、`reins status`、`reins doctor` 都给出开始时间、可能的原因和处理办法。Telegram 特有的几种：

| 现象 | 说明 |
|---|---|
| `401 Unauthorized` | 令牌无效或已被重置：去 BotFather 重新拿令牌，再运行一次 `reins bridge telegram` |
| `409 Conflict` | 另一个程序在收这个机器人的消息，例如 Claude Code 的 Telegram 插件；同一个机器人同一时间只能有一个接收方 |
| 连不上 api.telegram.org | 网络或代理问题；守护进程用 `service-proxy.env` 里的代理 |
| `403 Forbidden: bot was blocked by the user` | 你在 Telegram 里屏蔽了机器人 |

## 8. 安全

- **令牌：** 只存文件路径，由轮询进程运行时读取；`bridges/<名字>.json` 权限 0600；令牌和配对码不进日志、不进告警、不进环境变量。
- **只认一个聊天：** 只接受配对时记下的 `chat.id` 和 `from.id`，而且只限私聊。
- **消息来源：** 来自配对聊天的消息视为用户本人的话，但它和你在窗口里打字一样，只是一条请求：Agent 能做什么，仍由它自己会话的权限决定，Reins 不会因为消息来自 Telegram 就放宽任何权限。
- **残余风险：** 你的 Telegram 账号被盗，对方就能以你的身份给 Agent 发消息。这一点要在用户文档里写明；限额能止住刷屏，止不住冒充。
- **不监听端口：** 只有出站 HTTPS。

## 9. 抽象：以后接别的平台

轮询进程和导入逻辑只依赖一个很小的接口，第 1 版只有 Telegram 一个实现：

| 操作 | 作用 |
|---|---|
| `check()` | 令牌是否有效，返回机器人的名字（配对前和 `bridge list` 用） |
| `poll(offset, timeout)` | 取新消息，返回消息列表和新的 offset |
| `send(chat, text, reply_to)` | 发一条，返回平台的消息 ID |
| `diagnose(error)` | 把平台的错误翻译成原因和处理办法 |

飞书、Slack、邮件以后各写一个实现，配对、准入、投递、状态都不用改。

## 10. 文件布局

```text
~/.reins/link/
  bridges/<名字>.json        类型、令牌文件路径、绑定的会话、配对的 chat/user、offset、待用的配对码（0600）
  bridges/<名字>.sent.json   发出的 Telegram message_id → Reins 消息 ID，用于接回回复
  outbox/<名字>/             等待发到 Telegram 的消息
  inbound/<名字>/            从 Telegram 取回、等待塔台导入的消息
  status/<名字>.json         最近一次成功、断线原因和开始时间
```

bridge 和配对机器共用 `outbox/`、`inbound/`、`status/` 的目录规则，名字不能重复。

## 11. 实现顺序与验收

1. `core` 记录和地址、`store` 文件、`reins bridge telegram/list/remove`、配对。
2. 轮询进程、导入、发送、回复接回对话、诊断。
3. 文档和技能：技能里说明 `me@<bridge>` 是用户本人，汇报用 `reins send`，失败时转告原因而不是自己排查。

| 编号 | 场景 | 期望 |
|---|---|---|
| B1 | 正常配对 | 只有发了配对码的私聊被记下，配对码只能用一次 |
| B2 | 陌生人给机器人发消息 | 丢弃、不回复，留一条告警 |
| B3 | 你在 Telegram 发消息，会话关着 | 会话被拉起，收到一条来自 `me@<bridge>` 的消息 |
| B4 | 会话 `reins send me@<bridge>` | Telegram 收到，状态 `published` |
| B5 | 你在 Telegram 里回复机器人的一条消息 | 进入同一个对话，会话能 `reins reply` 接着回 |
| B6 | 轮询进程在写完 inbound、推进 offset 之前崩溃 | 重启后这条消息恰好一条 |
| B7 | 令牌失效、409 冲突、断网 | `reins bridge list` 和 `reins send` 说明原因和办法，恢复后自己继续 |
| B8 | 超过 32768 字符的汇报 | 按顺序分成几条发出 |
| B9 | 令牌出现在任何日志、告警、环境变量里 | 一处都没有 |

自动化测试用一个本机的假 Telegram API（只实现 `getMe`、`getWebhookInfo`、`getUpdates`、`sendMessage`），不连真实网络。最后用维护者的一个机器人实测 B1、B3、B4、B5 各一次。

## 12. 已定事项

| # | 问题 | 决定 |
|---|---|---|
| 1 | 收件人名字 | 一个 bridge 一个人；名字在初始化时用 `--as` 定下，默认 `me`，配对确认里写明完整地址 |
| 2 | Telegram 来的消息是否拉起会话 | 默认拉起，和本机消息一样；`reins bridge telegram --wake never` 可关掉 |
| 3 | 免打扰时段 | 不做，以后也不加；需要时由会话自己判断时间 |
