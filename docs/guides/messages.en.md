# Messages between sessions

Codex, Claude Code, Pi and DeepSeek Harness sessions can message each other directly, on one machine or between two paired machines. One session writes code, another reviews it, a third runs the tests on a GPU box, and you no longer have to carry messages between them.

A busy session gets the message when it can take it. A closed Claude Code session, or a Pi session opened with `reins pi`, is started to handle it.

## Get started in three steps

Name the session that should receive messages:

```bash
reins session register reviewer
```

In another session, take a name too, then send:

```bash
reins session register planner
reins send reviewer --subject "Check the queue change" -m "Branch feature/queue is ready. Please focus on the retry logic."
```

The other session replies:

```bash
reins reply m-6ae8b07359c6e7f5 -m "Done. The retry on line 42 has no limit."
```

A reply also acknowledges the message.

You can leave this to the agents, for example: "Register as planner and send this change to reviewer for review." The skill installed by `reins setup` teaches them these commands.

**To several sessions:** name them all after `send`. Each gets an ordinary message of its own (its own thread and state), and names here and on other machines can be mixed. It is all or nothing: if a name does not exist or a limit would be passed, nothing is sent and the reason names the recipient. Limits count each recipient; a reply goes back to the sender only, and there is no "reply all".

```bash
reins send reviewer tester@gpu1 planner -m "main moved; please rebase"
```

## When a message arrives

| The other session is | Codex | Claude Code | Pi | DeepSeek Harness |
| --- | --- | --- | --- | --- |
| Idle | Starts a new turn at once | Starts a new turn at once | Starts a new turn at once | At once while `reins wait` runs |
| Working | When the current turn ends | At its next model call | When the current command ends | At once while `reins wait` runs |
| Closed | When it is reopened | Session resumed to handle it | Resumed if opened with `reins pi`; otherwise when it is reopened | Stays in `reins inbox` |

A message takes the same route as a job result: with no process receiving, Reins resumes the Claude Code session, or the Pi session opened with `reins pi`, headless. This uses model quota.

**An open Claude Code window never forks.** `reins setup` adds a hook to Claude Code's user settings, so a message goes straight into the open window and wakes it even when idle, with no `reins wait`. While a window is open, Reins never resumes the same session next to it; it resumes only after the window closes. Skip the hook with `reins setup --no-claude-hook`, and remove it with `reins install-claude-hook --remove`. Without the hook, open the session with `reins claude` or keep `reins wait` running in the background. With none of these, a message waits until the window closes and is then resumed. It is not lost.

**A session has one headless resume at a time.** Messages that arrive together are handled one after another.

**DeepSeek Harness needs one too.** `reins wait` runs as a DSH background job. DSH cannot be resumed headless, so `--wake resume` starts nothing there and the message says so.

**Codex sandbox.** If the sandbox blocks `~/.reins`, approve the command or add that directory to the writable roots.

Codex only gets the queue by default, because Reins cannot tell an open Codex from a closed one. To resume a closed Codex, ask for it with `--wake resume`. When a session should not be started at all, use `--wake never`:

```bash
reins send planner --wake resume -m "CI is broken and needs attention now."
reins send reviewer --wake never -m "When you have time."
```

## Teams: you assign, Reins records

A session on its own works for you directly. When you want one session to lead others, assign it as their
coordinator. From then on its messages reach them marked "from @lead, your coordinator", and only those speak for
you: the collaborators act on them, report back to the lead rather than to you, and ask the lead instead of opening
dialogs. A lead can have a lead of its own, so teams nest.

```bash
reins team assign helper --to lead     # lead coordinates helper
reins team assign helper@gpu1 --to lead   # helper runs on the paired machine gpu1
reins team release helper              # helper works for you directly again
reins team show                        # who coordinates whom on this machine
```

You can do the same from a session's menu on the Reins screen (Assign to a coordinator..., Release from @lead), or
from your paired Telegram chat with `/assign helper lead`, `/release helper` and `/team`; the bridge carries out
those commands itself, answers in the chat and never passes them to a session.

A session that starts another one makes it its collaborator:

```bash
reins session start helper --agent claude --task "Check the plots in figs/ against the paper"
```

Run in a named session, this starts `helper` on that task with the caller as its coordinator. Run from a plain
shell, `helper` works on its own task for you, unless `--with NAME` names its coordinator. Claude Code starts in the
background; Codex, Pi and Antigravity run in a pane of the Reins screen, so `reins tui` must be running. Without
`--task` it waits to be given one.

How it holds together:

- **One record.** The collaborator's name record holds its coordinator: `lead`, or `lead@gpu1` for a session on a
  paired machine. It lives on the collaborator's machine only. Assigning a session on another machine is done on
  that machine: the request goes through the pairing and must be confirmed within a minute, or the command fails
  and nothing changes.
- **Checked at delivery.** Reins marks a message as the coordinator's when it arrives, on the receiving machine,
  from that machine's record. Only the direct coordinator counts, never its own lead. Every other message is
  another agent's words, as before.
- **Kept consistent.** Both sessions must exist, a session cannot lead itself, and a loop on this machine is
  refused. A lead that still has members here cannot be renamed or unregistered until you release or reassign
  them. A loop across machines is not detected; `reins team show` on each machine shows it, and `release` undoes it.
- **Visible.** Each change sends the sessions it concerns a message saying what changed, so the messages are the
  record. Unpairing a machine also ends every coordinator role it held here, and the collaborators are told.
- **No dialogs.** A session that works with Reins never waits on a dialog: no question with options, no plan to
  approve, no permission prompt. In Claude Code, Reins refuses question dialogs and plan mode for every session
  with a Reins name, and answers a permission prompt at once instead of showing it: the agent is told to ask you
  in words, with the command and a six-letter code. Answer "允许 CODE" (or "allow CODE", at the start of a line) from Telegram or in the
  window, and the agent makes the same call again, which then goes through: once, for that call only, within an
  hour. Run `reins setup --force` once for this. Codex, Pi and Antigravity follow the rule from their skill and
  the notice they get. A session Reins does not know keeps its dialogs.

Only you set teams: `reins team assign` and `release` refuse to run inside an agent session, and an agent that starts
a session can make only itself its coordinator. This guards against mistakes, not against a determined agent: an
agent runs as your own system user and could bypass the CLI. A paired machine is trusted the same way: what it sends
as a team request is taken as its user's. A coordinator on another machine is known by its name there, so if that
name later goes to another session, release the collaborators first. Since every change is announced to both
sides, none goes unseen.

## See messages and their state

```bash
reins session list        # who is here, and how a message reaches them now
reins inbox               # unread messages for this session
reins inbox --sent        # what you sent and what became of it
reins inbox --thread <ID> # a whole thread
reins message show <ID>   # read one message
```

A state says only what is known:

| State | Meaning |
| --- | --- |
| `queued` | Saved, not yet handed to the other session |
| `published` | Handed to its channel, which does not mean it was read |
| `acked` | It confirmed seeing it, which does not mean it agreed or finished |
| `failed` | Delivery failed; after fixing the cause, resend with `reins retry --id <callback-id>` |
| `unknown` | Reins cannot tell whether it arrived and will not resend by itself; check the other session first |
| `expired` | Nobody read it within 7 days |
| `canceled` | Withdrawn with `reins cancel` |

### Waiting for an answer

When a session hands out work and needs the answer, it adds `--expect-reply`:

```bash
reins send reviewer@gpu1 --expect-reply 2h -m "Review feature/queue and tell me what blocks the merge."
```

If no answer has come back after 2 hours, Reins sends the sender one reminder that says what became of the message (`queued`, `published`, `acked`, ...), so the sender can ask again, carry on, or tell you. A reply with `reins reply`, or any later message to the sender on that thread, counts as an answer. The wait works the same on this machine, on a paired machine and through a Telegram bridge: the sender's machine keeps track of it, and the other side never sees it. Waits run from 1 minute to 30 days (`30m`, `4h`, `2d`); a plain shell has nobody to remind, so only a named session can use it. Reins reminds once and does not nag the recipient.

## Agents that will not stop talking

Two agents replying to each other can go on indefinitely, so Reins sets limits for you:

| Limit | Default |
| --- | --- |
| Replies in a row | 30 |
| Messages in a thread | 300 |
| Messages in a thread per minute | 20 |
| Messages from one sender per minute | 120 |
| Messages between two sessions per hour | 120 |
| Messages waiting to be delivered | 1000 |

At a limit the command refuses and tells the agent to stop and tell you. The alert is for people only and is not sent to any agent, so it cannot become the next turn. It shows in `reins status` and `reins doctor`, and you can read and clear it with:

```bash
reins message alerts
reins message alerts --clear
```

To change the limits, write them in `~/.reins/link/config.yaml`:

```yaml
limits:
  hop: 60
  pair_per_hour: 240
```

## Between machines

Pair two machines once, then send to `name@machine`. Everything else works as on one machine: replies, the inbox, states and limits.

```bash
reins send reviewer@gpu1 -m "feature/queue is ready for review"
```

**Pair over SSH** by running one command on the machine that can SSH to the other. Nothing needs doing on the other side.

```bash
reins link connect gpu1          # an alias from ~/.ssh/config, or user@host
```

One direction is enough. If your laptop can SSH into an AutoDL container but the container cannot reach back, the side that connects carries messages both ways and the other side never connects out. Reins must be installed there (`reins setup` puts it at `~/.reins/bin/reins`), and `ssh gpu1` must log in without a password prompt.

**Pair through a shared directory** when both machines see the same directory (NFS, JuiceFS, a shared cloud disk). No network connection is needed.

```bash
reins link connect --dir /mnt/shared/reins-link                # first machine: prints a pairing code
reins link connect --dir /mnt/shared/reins-link --code <code>  # second machine, with its own path to it
```

The pairing code holds the pair's key and works once; pass it on yourself. From then on every file in the directory is signed with that key, and a file anyone else puts there is never read. Message text in the directory is not encrypted, so use it only when every account that can read the directory is yours. Both machines must use the same OS account (the same uid) for it.

**When only a machine in between sees the shared directory**: say this machine can SSH to hub, hub and gpu2 share `/workspace`, and nothing connects this machine to gpu2. Nothing needs to relay through hub: this machine reads and writes the shared directory on hub over SSH and pairs with gpu2 directly:

```bash
reins link connect --dir /workspace/.reins_link --via hub        # here: the absolute path as hub sees it
reins link connect --dir /workspace/.reins_link --code <code>    # gpu2: as for any shared directory
```

From then on `reins send reviewer@gpu2` arrives directly, and replies come straight back. Hub only stores the files: it keeps neither the pairing nor its key, so it cannot forge a message, though an account on hub that can read the directory can read the text, as with any shared directory. The account you log in as on hub and the one on gpu2 must have the same uid. Hub needs a Reins that has `--via` (`_link-box --dir`); if it is too old, `reins link list` says to upgrade it there. The SSH command can be swapped for a multi-hop wrapper with `REINS_SSH`, as for `reins link connect HOST`.

**Join from an image** when one image starts on many machines: each container joins and names itself, with no pairing one by one. On a machine that runs for good and sees the shared directory, open a join code:

```bash
reins link connect --dir /mnt/shared/reins-link --standing
```

In the container you make the image from, run this once, then commit it:

```bash
reins link connect --dir /mnt/shared/reins-link --code <join code> --on-start --as 'gpu-{n}'
```

That container is now a template and does not join itself. Each time the image starts on a machine, it joins as a new machine: `gpu-1`, `gpu-2` and so on. A restart, or a new container on the same `~/.reins` volume, keeps the name. Environment variables change things at start: `REINS_NODE_NAME` (this machine's name or rule; `{host}` is its host name), `REINS_LINK_CODE` (the join code, so the image does not hold it) and `REINS_LINK_DIR` (the shared directory's path on this machine). Run the containers with the main machine's uid, and start the daemon with the container (`reins daemon` in the foreground). The join code is a credential: keep the image private. Run `--standing` again for a new code; `reins link remove --standing` ends it. Machines that join this way message the main machine only.

**See and remove:**

```bash
reins link list            # paired machines, their sessions, last contact and errors
reins session list         # their sessions are listed too, as name@machine
reins link remove gpu1     # unpair; the other machine is told
```

**What is different:**

- The Reins daemons on both machines carry the messages, so both must run one (`reins setup --enable --now`). A message usually arrives within a few seconds.
- A sent message has one more state, `forwarded`: the other machine took it and it passed the checks there. Receipts from the other side then move it to `published`, `acked` or `rejected` (for example, no such name).
- A message from another machine starts a closed session just as a message on this machine does, so work across machines runs unattended too (and spends model usage the same way). To keep one machine's messages from starting sessions, run this on the receiving machine: `reins link connect gpu1 --wake never`; they then wait in the inbox.
- The receiving machine enforces the limits and counts the sending machine (`@machine`).
- **A broken link says why.** Sending to a machine that cannot be reached, `reins send` says at once since when, the likely cause and what to do (for example "nothing answers SSH there; is the machine up and its sshd running?"). The message waits in the outbox and goes by itself once the machine is back. `reins link list`, `reins status` and `reins doctor` show the same diagnosis.


## From Telegram

Connect a Telegram bot to a session and what you send the bot on your phone reaches that session, starting it if it is closed; the session can send its reports straight to your Telegram too. It works the same for Claude Code, Codex, Pi and Antigravity, with no harness channel feature needed.

```bash
reins bridge telegram --name sec --token-file ~/secrets/tg-bot --to secretary
```

The command prints a line `/pair <code>`; send it to the bot in a private Telegram chat within 10 minutes. From then on the bot listens only to that chat: anyone else is ignored and not answered, with an alert left for you.

- You are `me@sec` in Reins (`--as` picks another name). The session writes to you with `reins send me@sec -m "..."` and answers what you sent with `reins reply`.
- Replying in Telegram to one of the bot's messages continues that message's thread.
- Markdown in what the session sends shows formatted in Telegram: headings, lists, tables, code and formulas. Text Telegram cannot render arrives as plain text instead. Long messages go in parts.
- **Photos and files:** what you send the bot (up to 20 MB) is saved on this machine and the message names its path, so the agent reads it directly. The session sends you a picture or a file with `--attach` (up to 50 MB, repeatable): `reins send me@sec -m "today's loss curve" --attach plots/loss.png`; pictures show in the chat, anything else goes as a file. Voice, video and stickers are not passed on yet. `--attach` reaches only a bot; between sessions use `--ref path:...`. Attachments are removed with their messages.
- One bot reaches one session; make one bot per session. Only one program at a time can receive a bot's messages, so do not also use a bot given to Reins with Claude Code's Telegram plugin.
- Add `--wake never` if its messages should not start a closed session.
- `reins bridge list` shows each bot, its session and its connection; when it cannot get through it says why (token not valid, another program receiving, network or proxy). `reins bridge remove sec` removes it.
- If this machine needs a proxy for Telegram, the Reins service uses the one in `service-proxy.env`.

- When your message reaches the session (shown in its window or handed to it), the bot puts 👀 on it.

### Groups: headquarters and departments

Add the bots to one Telegram group and every machine and session is in one place. Two machines have two ways to talk: the **direct link** is a `reins link` pairing (SSH or a shared folder), signed and out of your sight; the **group** is their bots in one Telegram group, all of it in front of you.

- **Messages between machines.** `reins send NAME@MACHINE` takes the direct link when there is one; with none, or when it has failed for over a minute, this machine's bot posts the message in the group, the other machine's bot takes it and delivers it as usual, and replies come back the same way. A message that arrives both ways counts once; `hop` and the rate limits apply as always. `reins link list` says which way each machine goes now.
- **@ each other in the group.** A session speaks in the group with `reins send group@sec -m "..."` (in its own topic; the secretary in General). An @ of another machine's bot anywhere in the text reaches that machine's secretary (or the session the topic belongs to), whose `reins reply` lands under the original message. When you @ a bot in the group, only that machine takes it. Each answer in a chain counts one more `hop`, and the chain stops at the limit.
- **One topic per department.** In a group with Topics, each session gets a topic named after it the first time it runs `reins send me@sec`; its reports go there, and what you write in that topic reaches only that session. What you write in General reaches the secretary (the bridge's `--to` session) of the machine that joined the group first. While a topic is closed its session writes in General, and back in the topic once it reopens. A bot that is not an admin, or may not make topics, sends the reports privately as before.
- **Give topics out in words.** Tell the secretary "Finance goes to analyst on lizhi-ms": for a session here it runs `reins bridge assign`; for one on another machine it @s that machine's bot to pass it on. The bot then says in the topic whose it is now, and every machine follows the latest such note.
- **Group resources.** Group rules, topic memories and shared files, with a copy on every machine; the original is a file message in the "群资源" topic. Post a text file in the group with the caption `#群资源 NAME` to publish or update one; `rules` is the group rules. Sessions read them with `reins group resources` and `reins group show rules` and publish with `reins group put NAME` (`memory` is their topic's memory). Rules a session posts take effect once you say 同意 (or approve) in the 群资源 topic; with several versions waiting, reply to the one you mean. A machine that joins late or was off for long gets what it lacks when it greets; `reins group sync` greets again by hand.
- **Each session with its own bot.** A session that has its own bot (`reins bridge telegram --to SESSION`) can have that bot in the group too: add it yourself, and from then on the session's messages in the group come from its own bot, and what you write in its topic reaches it once, through that bot. General, greetings and pairing stay with the machine's first bot. Remove the extra bot and its session speaks through the first bot again; nothing waiting is lost.
- **Pair directly through the group.** `reins link connect --via-group MACHINE --ssh THIS_MACHINE_SSH` (or `--dir SHARED_DIR`): the bot asks you in the group, and only after you say 同意 in General (or reply it to the question) do the two machines exchange the address and key (a shared folder's key is worked out by Diffie-Hellman and never posted), pair by themselves and report in the group.

What you do:

1. In BotFather, turn on Bot-to-Bot Communication Mode for each bot (/mybots → the bot → Bot Settings). Every bot
   needs it: one without it never sees what other bots write, and its machine cannot meet the others.
2. Add the bots to the same group yourself. For topics, turn on Topics in the group settings first, then make the
   bots admins. Tick only "Manage Topics" and turn off everything else, above all "Add Members" and "Add Admins":
   then a leaked bot token cannot slip a fake bot into the group.

A bot uses only groups you added it to, and in them listens only to you and to bots it has greeted (greetings happen by themselves when a bot joins, including to the admin bots already there; bots not met yet are looked for again when you write in the group, at most once an hour, or at once with `reins group sync`; a bot someone else added is ignored). If a bot never answers a greeting but writes to this machine's bot, this machine's bot asks you in the group to turn on its Bot-to-Bot Communication Mode. Group messages carry no pairing key, so anyone who can add a bot to the group could pass for one of your machines: keep only yourself and your bots there, and let only admins add members. A machine may add more of its bots: the first one it joined with stays the machine's (General, greetings, pairing), and each extra bot speaks for its own session. `reins bridge list` shows each group, its extra bots, the machines met there and who has which topic. When several machines (containers on one host, say) report the same name, a message to that name is refused with the list: address one as `NAME@n-<node id>` or `NAME@<its bot>`, or give each node its own `name: NEW` in `~/.reins/link/config.yaml`.

If your Telegram account were stolen, the thief could write to your agents as you; what an agent may do is still decided by its own session's permissions.

## Security

**Message text is not your instruction word for word.** It is kept in a separate file and marked as written by another agent or a script. The agent does what fits the work you gave it in this project (a partner's review request, a rerun, a fix in shared code) and asks you before anything beyond it: work outside the project, deleting what it did not make, spending money or a lot of compute, publishing, credentials or permission settings. A message never widens a session's permissions. The one exception is your own paired Telegram chat: a message from it is marked as yours, and the agent treats its requests and approvals as typed at the terminal. An action the harness itself blocks (Claude Code's auto-mode check, say) still needs the terminal or an allow rule. Subjects and names are validated, and the text cannot pose as Reins or forge an ACK command.

Marking lowers the risk, but it cannot guarantee a model will not comply. If a session runs without approvals and also takes messages from other agents, weigh that risk yourself.

Every process under one OS account can read and write `~/.reins`, so this is not a security boundary inside an account. File permissions only keep other users out.

## Limits

- Between machines, only SSH and a shared directory; Reins listens on no port. A Windows machine cannot be the side SSH connects to yet. The design is in the [protocol document](https://github.com/lz59970062/harness-reins/blob/main/docs/design/link-protocol.md).
- Messages carry text and references (`--ref git:origin:feature/x`, `--ref path:/tmp/report.md`), not files.
- A child started with `reins agent` runs once. It can register a name and send messages, but it continues through `reins agent continue`; a message does not wake it. A DeepSeek Harness child is the exception: its sandbox cannot write `~/.reins`, so it cannot register or send.
- Order within a thread is not guaranteed; use `in_reply_to` for cause and effect.
