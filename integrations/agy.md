# Antigravity 接入

在 Google Antigravity CLI（`agy >= 1.6`）的会话里交出一个长任务，结束这一轮，任务跑完时结果直接回到**同一个对话**：通过 Antigravity 官方的共享本地 CLI 服务器（`agy server` / `agy --server`），窗口开着就实时在窗口里显示并执行，窗口关了也照常由共享服务器接续，你随时可以从 `reins tui` 或 `agy --server` 打开观看——**全程无需 `reins wait`**。

## 安装

```bash
reins setup --force --enable --now
```

`reins setup` 默认就会把 Antigravity 专用技能装到 `~/.gemini/config/skills/harness-reins`（与 Codex、Claude Code 一样，无需额外开关）。守护进程在自己的 `PATH` 和 `~/.local/bin/agy` 里找 `agy`；装在别处时设置 `REINS_AGY_BIN`。

建议在 `agy` 里运行 `/config`，把 **Shared Server** 设为 `auto-start`（或直接通过 `reins tui` 打开会话）。检查状态：

```bash
reins doctor --agent agy --session "$ANTIGRAVITY_CONVERSATION_ID"
```

## 回调怎样回到对话

Antigravity 给 Agent 执行的每条命令都设置 `ANTIGRAVITY_CONVERSATION_ID`，`reins run` 据此自动绑定当前对话：

```bash
reins run --cwd "$PWD" --task "train model" -- python train.py
```

提交后直接结束本轮即可，不需要挂 `reins wait`：

| 对话的状态 | 回调怎样到达 |
| --- | --- |
| 运行在共享服务器（`agy --server` / `reins tui`） | 守护进程直接通过 `agy --server --resume <id> --prompt-interactive=...` 投递到同一个共享对话，开着的窗口实时显示并执行，忙时自动排队 |
| 没有进程打开它 | 守护进程自动确保 `agy server` 运行并通过它投递，你随时可在 `reins tui` 或 `agy --server` 里打开观看或介入 |
| 外部独立窗口开着（`--no-server`） | 守护进程绝不并发写入独立窗口，回调等待该窗口关闭或改用 `agy --server` 重连 |

投递正文写入队列目录内 `0o600` 私有文件（`<queue>/agy-prompts/`），命令行不暴露任务或消息内容。

守护进程通过检查 `~/.gemini/antigravity-cli/presence/<对话 ID>.lock` 的持锁进程来防止分叉：只有确认持锁进程正是运行中的 `agy server`（或锁空闲）时才通过 `agy server` 投递；任何独立进程持锁时都严格等待，绝不双写。

## 消息

`reins session register NAME` 之后，其他会话可以用 `reins send NAME` 找到这个对话。运行在 `agy server` 上时，消息直接送达（`reins session list` 显示 `live`）；没有进程打开对话时由守护进程通过 `agy server` 自动投递（`--wake never` 则只放进收件箱）。

## 沙盒

Antigravity 的 Auto 模式在终端沙盒里执行命令，沙盒看不到主目录，而 Reins 和它的队列都在主目录下。技能会让 Agent 从第一次起就在沙盒外运行 Reins 命令；投递时 Reins 会通过 `--settings` 放行 ACK、回复、发消息和 goal 记账命令（保留你原有 `settings.json` 中的全部权限与 `deny` 规则）。

## 验证情况与限制

- 需要 `agy >= 1.6`（支持 `agy server`）。已在 Linux 上用 `agy 1.6.1` 实测：交互窗口（`agy --server`）空闲与忙时无需 `reins wait` 直接收到回调与新 turn、通过私有文件读取并自动执行沙盒外 `reins ack`、客户端断开后共享服务器继续跑完当前 turn。
- Windows 暂不支持 `agy server` 投递。
- `reins tui` 面板会列出 Antigravity 对话，打开和新建窗格一律走 `agy --server`，即使后台正在处理回调也可随时进入观看。
- 首次访问的新目录需先运行一次 `agy` 接受目录信任，Reins 不会自动替你确认目录信任提示。
- 对话被删除后，Reins 不会再投递：`agy --resume` 遇到不认识的 ID 会新建一个对话，所以回调直接标记为 blocked。
- 暂不支持 Antigravity 作为子 Agent（`reins agent agy`）。
