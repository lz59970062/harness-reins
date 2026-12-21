# Antigravity

Hand a long job off from a Google Antigravity CLI (`agy >= 1.6`) conversation, end the turn, and the result comes
back directly to **the same conversation** through Antigravity's shared local CLI server (`agy server` /
`agy --server`). Open windows update live, closed conversations continue on the shared server so you can attach
anytime via `reins tui` or `agy --server`, and **no `reins wait` is needed**.

## Install

```bash
reins setup --force --enable --now
```

`reins setup` installs the Antigravity skill in `~/.gemini/config/skills/harness-reins` by default (alongside Codex
and Claude Code — no extra flag needed). The daemon finds `agy` on its `PATH` or at `~/.local/bin/agy`; set
`REINS_AGY_BIN` for another place.

In `agy`, open `/config` and set **Shared Server** to `auto-start` (or open sessions through `reins tui`). Check:

```bash
reins doctor --agent agy --session "$ANTIGRAVITY_CONVERSATION_ID"
```

## How a callback reaches the conversation

Antigravity sets `ANTIGRAVITY_CONVERSATION_ID` for every command its agent runs, so `reins run` binds the current
conversation by itself:

```bash
reins run --cwd "$PWD" --task "train model" -- python train.py
```

End your turn after submitting — no `reins wait` is needed:

| The conversation | How the callback arrives |
| --- | --- |
| Hosted on the shared server (`agy --server` / `reins tui`) | The daemon delivers directly through `agy --server --resume <id> --prompt-interactive=...` into the same shared conversation. Open windows update live and busy turns queue in order |
| Not open anywhere | The daemon ensures `agy server` is running and delivers through it so you can open the conversation in `reins tui` or `agy --server` at any time |
| Open in an external standalone window (`--no-server`) | Reins never writes concurrently beside a standalone window; callbacks wait until that window closes or reconnects via `agy --server` |

Delivery payloads are staged in private `0o600` files under `<queue>/agy-prompts/` so task and message contents
never appear on process command lines.

To prevent forking, the daemon inspects the lock holder of `~/.gemini/antigravity-cli/presence/<conversation id>.lock`
and delivers only when the running `agy server` is the sole holder (or the lock is free).

## Messages

After `reins session register NAME`, other sessions reach this conversation with `reins send NAME`. Conversations on
`agy server` receive messages directly (`reins session list` shows `live`); closed conversations are delivered via
`agy server` (`--wake never` keeps them in the inbox instead).

## Sandbox

Antigravity's Auto mode runs commands in a terminal sandbox that hides your home directory, where Reins and its queue
live. The skill instructs the agent to run Reins commands outside the sandbox from the first attempt. During
delivery, Reins passes `--settings` allow rules for its ACK, reply, send and goal bookkeeping commands while
preserving your existing `settings.json` permissions and `deny` rules.

## Verified, and limits

- Requires `agy >= 1.6` (with `agy server`). Tested on Linux with `agy 1.6.1`: idle and busy live delivery into open
  `agy --server` windows without `reins wait`, private prompt file staging, automatic unsandboxed `reins ack`, and
  clean SIGHUP detach keeping turns running on the server.
- Windows is not supported for `agy server` delivery yet.
- `reins tui` lists Antigravity conversations and always opens/starts panes via `agy --server`, allowing live attach
  even while a callback turn is running.
- Untrusted directories must be trusted once interactively in `agy`; Reins never auto-confirms workspace trust.
- A deleted conversation is never resumed: `agy --resume` starts a new conversation for an unknown id, so the
  callback is marked blocked instead.
- Antigravity does not run as a child agent yet (`reins agent agy`).
