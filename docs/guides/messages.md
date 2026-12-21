# 会话之间发消息

Codex、Claude Code、Pi 和 DeepSeek Harness 会话可以直接互相发消息，同一台机器上可以，配对过的两台机器之间也可以。一个会话写代码，另一个审查，第三个在 GPU 机器上跑测试，它们之间不用你来回转述。

对方在忙，消息会排队；对方已关闭，Claude Code 和用 `reins pi` 打开的 Pi 会被自动拉起来处理。

## 三步开始

在要接收消息的会话里起个名字：

```bash
reins session register reviewer
```

在另一个会话里，同样先起名，然后发送：

```bash
reins session register planner
reins send reviewer --subject "检查队列改动" -m "分支 feature/queue 可以看了，重点看重试逻辑。"
```

对方收到后回复：

```bash
reins reply m-6ae8b07359c6e7f5 -m "看完了，第 42 行的重试没有上限。"
```

回复同时也算确认收到。

也可以直接让 Agent 来做，例如告诉它：“注册为 planner，把这个改动发给 reviewer 审查”。`reins setup` 安装的技能已经教过它这些命令。

**发给几个会话：** 在 `send` 后面多写几个名字，每人收到一条普通消息（各自的对话、各自的状态），本机和其他机器的名字可以混着写。要么全发，要么全不发：有一个名字不存在或超了限额，就一条都不发，并说明是哪个。限额按每个收件人分别计算，回复只回给发送方，没有“回复全部”。

```bash
reins send reviewer tester@gpu1 planner -m "主分支已更新，请各自 rebase"
```

## 消息什么时候到

| 对方的状态 | Codex | Claude Code | Pi | DeepSeek Harness |
| --- | --- | --- | --- | --- |
| 空闲 | 立刻开始新一轮 | 立刻开始新一轮 | 立刻开始新一轮 | `reins wait` 运行时立刻收到 |
| 正在工作 | 这一轮结束后收到 | 下一次模型调用时收到 | 当前命令结束后收到 | `reins wait` 运行时立刻收到 |
| 已关闭 | 重新打开后收到 | 自动恢复会话来处理 | `reins pi` 打开的自动恢复；其他的重新打开后收到 | 留在 `reins inbox` |

消息和任务结果走同一条路：没有进程在接收时，Reins 用无头方式恢复 Claude Code 会话或 `reins pi` 打开的 Pi 会话。这会消耗模型额度。

**开着的 Claude Code 不会分叉。** `reins setup` 在 Claude Code 的用户设置里加一个钩子，消息直接进开着的窗口，窗口空闲时也能叫醒它，不用再运行 `reins wait`。只要窗口开着，Reins 就不会在它旁边恢复同一个会话；关闭之后才恢复。不想加钩子就用 `reins setup --no-claude-hook`，移除用 `reins install-claude-hook --remove`。没有钩子时，也可以用 `reins claude` 打开会话，或者让 `reins wait` 在后台运行；三者都没有时，消息等到窗口关闭后再恢复处理，不会丢。

**一个会话同一时间只有一个无头恢复。** 同时到的多条消息按顺序逐条处理。

**DeepSeek Harness 也需要。** `reins wait` 作为 DSH 后台作业运行。DSH 不能 headless 恢复，所以 `--wake resume` 在这里不会启动任何进程，消息里会说明这一点。

**Codex 沙箱。** 如果沙箱挡住了 `~/.reins`，批准这条命令，或者把这个目录加进可写目录。

Codex 默认只进队列，因为 Reins 分不清它是开着还是已关闭。要恢复已关闭的 Codex，明确加上 `--wake resume`。任何会话都不想被拉起时，用 `--wake never`：

```bash
reins send planner --wake resume -m "CI 挂了，需要现在处理。"
reins send reviewer --wake never -m "有空再看。"
```


## 团队：你来指派，Reins 来记录

单独干活的会话直接为你工作。想让一个会话带领其他会话时，把它指派为它们的协调者。之后它发出的消息到达时会标明“来自你的协调者 @lead”，也只有这些消息代表你：协作者照办，向协调者汇报而不是越级找你，有问题问协调者而不是弹对话框。协调者自己也可以有协调者，所以团队可以分多级。

```bash
reins team assign helper --to lead        # lead 协调 helper
reins team assign helper@gpu1 --to lead   # helper 在已配对的机器 gpu1 上
reins team release helper                 # helper 重新直接为你工作
reins team show                           # 本机谁由谁协调
```

在 Reins 界面里，会话的菜单也能做同样的事（Assign to a coordinator...、Release from @lead）；在已配对的 Telegram 聊天里发 `/assign helper lead`、`/release helper`、`/team` 也行。这几条命令由桥自己执行并在聊天里回复结果，不会转给任何会话。

一个会话拉起的新会话，自动成为它的协作者：

```bash
reins session start helper --agent claude --task "对照论文检查 figs/ 里的图"
```

在有名字的会话里运行，会拉起 `helper` 去做这件事，协调者就是发起的会话。从普通终端运行，`helper` 单独为你干活，除非用 `--with 名字` 指定协调者。Claude Code 在后台启动；Codex、Pi 和 Antigravity 跑在 Reins 界面的窗格里，所以需要 `reins tui` 开着。不给 `--task` 时它等着被派活。

这套机制怎么运作：

- **只存一处。** 协调者记在协作者的名字记录里：`lead`，或者配对机器上的 `lead@gpu1`。这条记录只存在协作者所在的机器上。指派另一台机器上的会话时，改动在那台机器上进行：请求通过配对通道送过去，必须在一分钟内确认，否则命令报错，什么都不变。
- **投递时核对。** 消息到达时，Reins 在收件的机器上按那台机器的记录判断，是协调者发的就加上标明。只认直接协调者，不认协调者的协调者。其他消息照旧算作另一个 agent 的话。
- **保持一致。** 两个会话都必须存在，会话不能协调自己，本机能查到的环会被拒绝。一个协调者在本机还有下级时，不能改名或注销，要先解除或改派。跨机器形成的环查不出来，各台机器上的 `reins team show` 能看到，用 `release` 解开。
- **改动可见。** 每次改动都会给相关会话发一条消息说明改了什么，这些消息本身就是记录。解除与某台机器的配对时，那台机器上的协调者在本机的身份也随之失效，协作者会收到通知。
- **不弹对话框。** 跟 Reins 协作的会话从不停在对话框上：不弹带选项的提问，不弹等你批准的计划，也不弹权限确认。Claude Code 里，凡是登记了 Reins 名字的会话，Reins 都会拒绝提问对话框和计划模式；遇到权限确认也不弹出来，而是当场答复，让 agent 用文字问你，附上命令和一个六个字母的短码。你在 Telegram 或窗口里回“允许 短码”（或 allow 短码，写在一行开头），agent 再发一次同样的调用就能通过：只对这一个调用、只用一次、一小时内有效。需要运行一次 `reins setup --force`。Codex、Pi 和 Antigravity 按技能和收到的通知来。Reins 不认识的会话照常弹。

团队只能由你设置：`reins team assign` 和 `release` 在 agent 会话里运行时会拒绝，agent 拉起会话时也只能把自己设为协调者。这只防误用，防不住存心绕过的 agent：agent 和你是同一个系统用户，可以绕开命令行。已配对的机器也按同样的方式信任：它发来的团队请求视为它那边用户的操作。另一台机器上的协调者按它在那台机器上的名字识别，如果那个名字以后给了别的会话，请先解除协作者。好在每次改动都会通知双方，不会悄无声息。

## 查看消息和状态

```bash
reins session list        # 有哪些会话，消息现在怎么到达
reins inbox               # 这个会话的未读消息
reins inbox --sent        # 自己发的消息和它们的状态
reins inbox --thread <ID> # 整个对话
reins message show <ID>   # 读一条消息
```

状态只说明已知的事实：

| 状态 | 含义 |
| --- | --- |
| `queued` | 已保存，还没交给对方 |
| `published` | 已交给对方的通道，不代表已读 |
| `acked` | 对方确认看过，不代表同意或完成 |
| `failed` | 投递失败，修好后用 `reins retry --id <回调ID>` 重发 |
| `unknown` | 无法确定是否送达，Reins 不会自动重发，先看对方会话再决定 |
| `expired` | 7 天内没人读 |
| `canceled` | 被 `reins cancel` 撤销 |

### 等对方回复

会话派出任务、需要等结果时，加上 `--expect-reply`：

```bash
reins send reviewer@gpu1 --expect-reply 2h -m "审一下 feature/queue，告诉我什么挡住了合并。"
```

2 小时后还没收到回复，Reins 会给发件会话发一次提醒，写明那条消息现在的状态（`queued`、`published`、`acked` 等），由它决定再问一次、先做别的，还是告诉你。用 `reins reply` 回复，或者之后在同一个对话里发给发件人的任何消息，都算回复。本机、配对的另一台机器、Telegram 桥接都一样：等待只记在发件人这台机器上，对方看不到。时长从 1 分钟到 30 天（`30m`、`4h`、`2d`）；普通 shell 没有可提醒的会话，只有命名会话能用。Reins 只提醒一次，也不会去催收件人。

## 防止 Agent 没完没了

两个 Agent 互相回复可能一直停不下来。Reins 替你设了上限：

| 限制 | 默认值 |
| --- | --- |
| 连续回复层数 | 30 |
| 单个对话的消息数 | 300 |
| 单个对话每分钟消息数 | 20 |
| 同一发送方每分钟消息数 | 120 |
| 两个会话之间每小时消息数 | 120 |
| 等待投递的消息总数 | 1000 |

达到上限后，命令拒绝发送并让 Agent 停下来告诉你。这个提醒只给人看，不会再发给任何 Agent，所以不会变成下一轮对话。在 `reins status` 或 `reins doctor` 里能看到，用这条命令查看和清除：

```bash
reins message alerts
reins message alerts --clear
```

需要调整时写在 `~/.reins/link/config.yaml`：

```yaml
limits:
  hop: 60
  pair_per_hour: 240
```

## 跨机器

两台机器配对一次，之后用 `名字@机器` 发消息，其余用法和本机完全一样：回复、收件箱、状态、限额都照常。

```bash
reins send reviewer@gpu1 -m "分支 feature/queue 可以看了"
```

**用 SSH 配对**：能 SSH 到对方的那台机器上运行一次，不用在对方那边做任何事。

```bash
reins link connect gpu1          # gpu1 是 ~/.ssh/config 里的别名，或者 user@host
```

只有一个方向能连也没关系，比如你的电脑能 SSH 进 AutoDL 容器，容器连不回来：两个方向的消息都由连接的那一方搬运，被连的一方不需要任何出站连接。对方要装好 Reins（`reins setup` 会放在 `~/.reins/bin/reins`），`ssh gpu1` 要能免密码登录。

**用共享目录配对**：两台机器能看到同一个目录时（NFS、JuiceFS、共享云盘），不需要网络连接。

```bash
reins link connect --dir /mnt/shared/reins-link                 # 第一台：打印一行配对码
reins link connect --dir /mnt/shared/reins-link --code <配对码>  # 第二台：用它自己看到的路径
```

配对码里有这对机器的密钥，只能用一次，请自己转给对方。之后目录里的每个文件都带这个密钥的签名，没有密钥的人放进来的文件不会被读取。目录里的消息正文是明文，所以只用在所有能读这个目录的账号都是你自己的时候。两边要用同一个系统账号（同一个 uid）访问它。

**共享目录只在中间那台机器上**：比如本机能 SSH 到 hub，hub 和 gpu2 共享 `/workspace`，本机和 gpu2 之间不通。不用让 hub 转发，本机通过 SSH 读写 hub 上的共享目录，直接和 gpu2 配对：

```bash
reins link connect --dir /workspace/.reins_link --via hub          # 本机：路径写 hub 上看到的绝对路径
reins link connect --dir /workspace/.reins_link --code <配对码>     # gpu2：和普通共享目录一样
```

之后 `reins send reviewer@gpu2` 直接送达，回复也直接回来。hub 只存文件，不保存这对机器的配对和密钥，也就伪造不了消息；但 hub 上能读这个目录的账号能看到正文，和普通共享目录一样。本机登录 hub 用的账号要和 gpu2 上的账号是同一个 uid。hub 上的 Reins 要支持 `--via`（`_link-box --dir`）；版本太旧时，`reins link list` 会提示去 hub 上升级。本机发出的 SSH 命令和 `reins link connect HOST` 一样，可以用 `REINS_SSH` 换成多跳的包装脚本。

**从镜像自动入网**：一个镜像在多台机器上启动，每个容器自己入网、自己起名，不用逐台配对。在一台长期运行、能看到共享目录的机器上开一个入网码：

```bash
reins link connect --dir /mnt/shared/reins-link --standing
```

在做镜像的容器里运行一次，然后 commit：

```bash
reins link connect --dir /mnt/shared/reins-link --code <入网码> --on-start --as 'gpu-{n}'
```

这个容器从此是模板，自己不入网。镜像每在一台机器上启动一次，就作为新机器入网，依次叫 `gpu-1`、`gpu-2`……重启、或 `~/.reins` 在持久卷上的重建，名字都不变。启动时可以用环境变量改：`REINS_NODE_NAME`（这一台的名字或规则，`{host}` 是主机名）、`REINS_LINK_CODE`（入网码，这样镜像里就不含它）、`REINS_LINK_DIR`（这台机器上共享目录的路径）。容器要以和主机相同的 uid 运行，daemon 要随容器启动（前台 `reins daemon`）。入网码就是凭证，镜像不要公开；再运行一次 `--standing` 换新码，`reins link remove --standing` 停用。入网的机器只和主机互发消息。

**查看和解除：**

```bash
reins link list            # 配对的机器、对方的会话、最近一次连通和错误
reins session list         # 对方的会话也在里面，名字带 @机器
reins link remove gpu1     # 解除配对，对方也会收到通知
```

**几点不同：**

- 消息由两边的 Reins 后台进程搬运，所以两台机器都要运行着 daemon（`reins setup --enable --now`）。一条消息通常几秒内送到。
- 发出去的消息多一个状态 `forwarded`：对方已经收下并通过了检查。对方的回执会把状态更新为 `published`、`acked` 或 `rejected`（比如名字不存在）。
- 会话不在时，另一台机器的消息和本机消息一样会把它拉起来处理，所以跨机器也能无人值守运行（同样消耗额度）。不想让某台机器的消息拉起会话，在接收的那台机器上设置：`reins link connect gpu1 --wake never`，它的消息就只进收件箱。
- 限额由接收的一方执行，按发送的机器计（`@机器`）。
- **连不上时会直接说原因。** 往一台连不上的机器发消息，`reins send` 当场提示它从什么时候断的、可能的原因和该怎么做（比如“nothing answers SSH there; is the machine up and its sshd running?”），消息留在发件箱，恢复后自己发出。`reins link list`、`reins status` 和 `reins doctor` 显示同样的诊断。


## 从 Telegram

给一个会话接上一个 Telegram 机器人，你在手机上发给机器人的消息就会送到这个会话，会话关着就把它拉起来；会话也能把汇报直接发到你的 Telegram。Claude Code、Codex、Pi、Antigravity 都一样，不需要 Harness 自己的 channel 功能。

```bash
reins bridge telegram --name sec --token-file ~/secrets/tg-bot --to secretary
```

命令会打印一行 `/pair <配对码>`，在 Telegram 里私聊机器人发出去，10 分钟内有效。之后机器人只认你这个聊天，别人发来的一律忽略、不回复，只留告警。

- 你在 Reins 里的地址是 `me@sec`（`--as` 可改名字），会话用 `reins send me@sec -m "..."` 给你发消息，用 `reins reply` 回复你发来的那条。
- 你在 Telegram 里“回复”机器人的某条消息，就接在那条消息的对话后面。
- 会话发来的 Markdown 在 Telegram 里按格式显示：标题、列表、表格、代码、公式都行；Telegram 渲染不了的改按纯文本送到。长消息自动分成几条。
- **图片和文件：** 你发给机器人的照片和文件（最大 20 MB）保存到本机，消息里附上它们的路径，Agent 直接读取。会话用 `--attach` 发图片或文件给你（最大 50 MB，可重复写）：`reins send me@sec -m "今天的损失曲线" --attach plots/loss.png`，图片在 Telegram 里直接显示，其他按文件发送。语音、视频、贴纸暂不转发。`--attach` 只能发给机器人，会话之间请用 `--ref path:...`。附件和消息一起按保留期清理。
- 一个机器人对应一个会话，想接几个会话就建几个机器人。同一个机器人同一时间只能有一个程序在收消息，所以交给 Reins 的机器人不要再同时给 Claude Code 的 Telegram 插件用。
- 不想让它的消息拉起会话，加 `--wake never`。
- `reins bridge list` 显示每个机器人、绑定的会话和连接状态；连不上时说明原因（令牌失效、被别的程序占着、网络或代理）。`reins bridge remove sec` 删除。
- 这台机器访问 Telegram 要代理时，Reins 后台服务用 `service-proxy.env` 里配的代理。

- 你发的消息送到会话（进了窗口或交给了会话）时，机器人给它点一个 👀。

### 群：总部和部门

把机器人拉进一个 Telegram 群，几台机器、几个会话就都在一个地方。机器之间有两种通道：**直连**是 `reins link` 配对（SSH 或共享目录），有签名，你看不到；**群聊**是各台机器的机器人在同一个群里，你都看得到。

- **机器之间传消息。** `reins send 名字@机器` 有直连就走直连；没有直连，或者直连断开一分钟以上，就由本机的机器人发到群里，对方机器的机器人收下，照常送到会话；回复也走群。同一条消息两边都送到时只算一条，`hop` 和频率上限照样生效。`reins link list` 写明每台机器现在走哪条。
- **在群里互相 @。** 会话用 `reins send group@sec -m "..."` 在群里说话（发在自己的话题里，秘书发在 General），正文任意位置 @ 另一台机器的机器人，那台机器的秘书（或话题对应的会话）就收到，它 `reins reply` 的回复接在原消息后面。你在群里 @ 某个机器人，只有那台机器收到。回复链每多一层 `hop` 加一，到上限就停。
- **一个话题一个部门。** 群开了话题（Topics）的话，每个会话第一次 `reins send me@sec` 时自动有一个以它命名的话题，之后它的汇报都发在那里，你在话题里说的话也只送到它。General 里的话送到最早接受这个群的那台机器的秘书（bridge 的 `--to` 会话）。话题关闭期间，那个会话改发到 General，重新打开后回到话题。机器人不是管理员、或者没有建话题的权限时，汇报照旧发私聊。
- **用说话指派话题。** 跟秘书说“金融部交给 lizhi-ms 的 analyst”：会话在本机，秘书运行 `reins bridge assign`；在别的机器，秘书 @ 那台机器的机器人转告。指派后机器人在话题里发一条“此话题现在归 …”，各台机器都按群里最新的一条认归属。
- **群资源。** 群规范、话题记忆和共享文件，每台机器各存一份，原件是“群资源”话题里的文件消息。你在群里发一个文本文件、说明写 `#群资源 名字` 就是发布或更新；`rules` 是群规范。会话用 `reins group resources`、`reins group show rules` 读，用 `reins group put 名字` 发布（`memory` 是它话题的话题记忆）。会话发的群规范要你在“群资源”话题里说“同意”才生效（同时有几版在等时，回复要批的那条文件消息）。后进群或停机很久的机器，打招呼时会自动补齐缺的资源；`reins group sync` 手动再打一次招呼。
- **会话用自己的机器人说话。** 有自己机器人的会话（`reins bridge telegram --to 会话`），可以把这个机器人也拉进群：你本人拉进去以后，这个会话在群里说的话就由它自己的机器人发，你在它话题里写的话也经这个机器人只送达一次。General、打招呼和配对仍由这台机器最早进群的机器人负责。把附加机器人移出群，它的会话就退回用主机器人说话，排着队的消息不丢。
- **经群建立直连。** `reins link connect --via-group 机器名 --ssh 本机SSH地址`（或 `--dir 共享目录`）：机器人在群里问你，你在 General 里说“同意”（或回复那条问题）之后两台机器才交换地址和密钥（共享目录用 Diffie-Hellman 算出密钥，密钥本身不进群），自动配对，结果写在群里。

你要做的：

1. 在 BotFather 里给每个机器人打开 Bot-to-Bot Communication Mode（/mybots → 机器人 → Bot Settings）。每个都要开：没开的机器人收不到别的机器人的消息，两台机器就认识不了。
2. 你本人把机器人拉进同一个群。要用话题，先在群设置里打开话题，再把机器人设成管理员。权限只勾“管理话题”，其余都关掉，尤其是“添加成员”和“添加管理员”：机器人的令牌泄露时，对方就没法往群里塞冒充的机器人。

机器人只认你本人拉它进的群，群里只认你本人和打过招呼的机器人（进群时自动打招呼，也会给群里已有的管理员机器人打招呼；没认识的，你在群里说话时每小时最多再找一次，`reins group sync` 立即再找；别人拉进来的机器人不理会）。某个机器人一直不回招呼却给本机机器人写消息，本机机器人会在群里提醒你给它打开 Bot-to-Bot Communication Mode。群里的消息没有配对密钥签名，能往群里加机器人的人就能冒充你的一台机器，所以群里只放你自己和你的机器人，并且只让管理员加成员。一台机器可以再拉自己的其他机器人进群：最早进群的那个仍代表这台机器（General、打招呼、配对），附加机器人各替自己的会话说话。`reins bridge list` 列出每个群、附加机器人、认识的机器和话题归属。几台机器（比如同一主机上的容器）报同一个机器名时，按名字发会被拒绝并列出它们：用 `名字@n-节点ID` 或 `名字@对方机器人` 指定，或者在各自的 `~/.reins/link/config.yaml` 里写 `name: 新名字` 给每个节点起不同的名字。

你的 Telegram 账号如果被盗，对方就能以你的身份给 Agent 发消息；Agent 能做什么仍由它自己会话的权限决定。

## 安全

**消息正文不原样等于你的指令。** 正文放在单独的文件里，并标明由其他 Agent 或脚本写成。符合你交给它的、本项目里的工作的要求（搭档请它审查、重跑、修共享代码里的问题），Agent 直接做；超出这个范围的先问你：项目以外的工作、删除不是它创建的东西、花钱或大量算力、对外发布、凭据或权限设置。消息从不扩大会话的权限。唯一的例外是你自己配对的 Telegram 聊天：从那里来的消息标明是你写的，Agent 把其中的要求和同意当作你在终端里说的。Harness 自己拦下的操作（比如 Claude Code 自动模式的安全检查）仍然要你到终端，或者加一条允许规则。主题和名字都经过校验，正文无法冒充 Reins 或伪造 ACK 命令。

标注能降低风险，但不能保证模型一定不照做。如果一个会话开着免审批模式，又要接收其他 Agent 的消息，就要自己评估这个风险。

同一个系统账号下的所有进程都能读写 `~/.reins`，所以这不是账号内部的安全边界，文件权限只防其他用户。

## 限制

- 跨机器只支持 SSH 和共享目录，Reins 不监听任何端口。SSH 的被连方暂不支持 Windows。设计见[协议文档](https://github.com/lz59970062/harness-reins/blob/main/docs/design/link-protocol.md)。
- 消息只传文字和引用（`--ref git:origin:feature/x`、`--ref path:/tmp/report.md`），不传文件。
- `reins agent` 启动的子 Agent 是一次性的，可以注册名字并发出消息，但结束后要用 `reins agent continue` 接着做，消息不会把它叫醒。DeepSeek Harness 子 Agent 例外：它的沙箱写不了 `~/.reins`，所以不能注册名字或发消息。
- 同一对话内的消息顺序不作保证，因果关系看 `in_reply_to`。
