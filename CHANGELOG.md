# Changelog

## 0.16.4 — 2026-12-21

- **Machines that were never paired find each other in a group.** A bot now greets the admin bots already in a
  group when it is added, and looks again (at most once an hour) when you write there, so two machines no longer
  wait for each other's bot to speak first. `reins group sync` greets each admin bot by name at once. Every bot
  needs Bot-to-Bot Communication Mode in BotFather (one side is not enough); when a bot writes to this machine's
  bot but never answers its greeting, this machine's bot says so in the group.
- **Several machines with one name.** Containers on one host report the same machine name; a message to that name
  no longer goes to whichever was met first. Reins refuses it and lists them; address one as `NAME@<node id>` or
  `NAME@<its bot>`, or give each node its own `name:` in `~/.reins/link/config.yaml` (or `REINS_NODE_NAME`).
  `reins reply` always goes back to the node the message came from.
- **A message refused on the other side comes back.** When the receiving machine refuses a message relayed through
  a group (no such session, say), it tells the sender, whose state turns `rejected` and whose session is told,
  instead of staying `published`. Both machines need 0.16.4 for this.
- **`reins setup` replaces an older daemon without systemd.** In containers that run the daemon on their own, setup
  used to reload the old daemon, which restarted the old version. It now stops it and starts the new one.

## 0.16.3 — 2026-12-21

- **Antigravity (`agy >= 1.6`) delivers directly through the shared local CLI server — no more `reins wait`.**
  Callbacks and messages now go straight into the live conversation via `agy server` / `agy --server` (with
  payloads staged in private `0o600` files under `<queue>/agy-prompts/` so secrets never appear on process
  command lines). Open `agy --server` windows update live and queue busy turns cleanly; closed conversations
  run on `agy server` so you can attach anytime from `reins tui` or `agy --server`. Standalone headless `agy -p`
  fallbacks and `reins wait` for Antigravity are removed; conversations opened in an external standalone
  `--no-server` window stay protected from concurrent writes until they close or reconnect via `agy --server`.
- **Upgrading:** run `reins setup --force` once, so the Antigravity skill stops telling agents to run
  `reins wait`. Antigravity callbacks are not supported on Windows in this release.
- **`reins setup` installs the Antigravity skill by default.** `--with-agy` is removed; plain `reins setup` now
  installs Codex, Claude Code and Antigravity skills together.

## 0.16.2 — 2026-12-18

- **Each session speaks through its own bot in the group.** A machine may now have several of its bots in one
  Telegram group. Add a session's own bot (`reins bridge telegram --to SESSION`) to the group yourself: from then on
  that session's messages there come from its own bot, and what you write in its topic reaches it once, through
  that bot. The bot that joined first stays the machine's: General, greetings, pairing and group resources go
  through it, and other machines do not see a new machine. Remove the extra bot, or its bridge, and the session
  speaks through the first bot again; nothing waiting is lost. If the first bot leaves, an extra one takes its place. `reins bridge list` shows the extra bots. Every
  machine in the group should run 0.16.2, so that the others take the extra bot's words as that machine's. A bot
  you added before its machine ran 0.16.2 was turned away then: remove it from the group and add it again.
- **No dialogs in sessions that work with Reins.** Claude Code sessions with a Reins name no longer open question
  dialogs or plan mode (only those with a coordinator or a chat app did), and no permission prompt holds them: Reins
  answers it at once and tells the agent to ask you in words, with the command and a six-letter code. Answer
  "允许 CODE" (or "allow CODE", at the start of a line) from Telegram or in the window, and the same call goes through when the agent makes
  it again: once, for that call only, within an hour. Run `reins setup --force` once for the new hook.
- Each bot counts its own group send limit.

## 0.16.1 — 2026-12-16

- **Talk in the group.** Sessions on different machines now talk to each other in the Telegram group, in front of
  you: `reins send group@BRIDGE` speaks there, and an @ of another machine's bot anywhere in the text (not only at
  the start) reaches that machine's secretary, or the session whose topic it is, whose `reins reply` answers under it.
  When you @ a bot, only that machine takes the message. Answers between bots count `hop`, so a chain stops at the
  limit. Bot messages sent as rich text are read too.
- **Greetings heal themselves.** Two bots whose greetings went missing (both answered General and both claimed the
  same topic) now greet each other the next time either speaks, at most once an hour; `reins group sync` greets by
  hand. A renamed group shows its new name in `reins bridge list`.
- **Topics follow the latest note.** Whose a topic is now follows the newest "This topic now belongs to ..." note in
  it, on every machine; a session that loses its topic is told. `reins bridge assign` can take back a topic another
  machine had; for a session on another machine, ask that machine's secretary.
- **Group resources.** Group rules (`rules`), topic memories (`topic-ID`) and shared files: the original is a file
  message in the group's "群资源" topic, and every machine keeps a copy. Upload a text file with the caption
  `#群资源 NAME`, or run `reins group put NAME`; read with `reins group resources` and `reins group show`. Rules a
  session posts wait for your 同意. A machine that greets gets the resources it lacks; messages from the group point
  at the rules and the topic's memory.
- **Pair directly through the group.** `reins link connect --via-group MACHINE --ssh DEST` (or `--dir DIR`) asks in
  the group; only after you answer 同意 do the machines exchange the address and key (a shared folder's key by
  Diffie-Hellman, never posted) and pair. `reins link list` shows whether each machine goes direct or through the
  group.
- The guide recommends giving group bots only "Manage Topics" among the admin rights.
- **Reading a message no longer asks for approval.** A message's `Read:` line is now `reins readmsg ID`, a read-only command that prints its text, and `reins setup` allows it in Claude Code next to `reins ack`. Agents used to open the file under `~/.reins` with a shell command of their own, which Claude Code asked about every time. Run `reins setup --force` once for the new allow rule.

## 0.16.0 — 2026-12-14

- **A Telegram group as headquarters.** Add your bots to one group and machines and sessions meet there:
  - Two machines that are not paired, or whose pairing has failed for over a minute, still reach each other:
    `reins send NAME@MACHINE` goes through the group, the other machine's bot delivers it as usual, and replies come
    back the same way. Bots greet each other when they join, so you set up nothing beyond adding them. A message that
    arrives both ways counts once; `hop` and the rate limits apply as always, and each bot posts at most 20 messages
    a minute in a group.
  - In a group with Topics, each session gets its own topic the first time it writes to you, and what you write in
    that topic reaches only it. General reaches the bridge's own session, which gives topics you make yourself to a
    session with the new `reins bridge assign`. A closed topic sends its session back to General.
  - Your part: turn on Bot-to-Bot Communication Mode in BotFather for each bot, add them to the group yourself, and
    for topics turn on Topics, then make them admins with "Manage Topics". A bot uses only groups you added it to
    and listens there only to you and to the bots it greeted. Group messages carry no pairing key, so keep only yourself and your bots in
    the group and let only admins add members.
- A message you send from Telegram gets 👀 once it reaches its session.
- The chat-app side is now one platform interface (rooms, topics, addressing a bot, marks), so another chat app is
  a new class rather than changes throughout; Telegram is the first.
- The daemon no longer logs `failed to enqueue callback: goal X is not active` every two seconds. A task whose goal
  ended or was blocked while it ran could never queue its result, so the daemon retried forever (thousands of lines an hour). The
  result now reaches the session, no longer counted towards that goal.
- `reins status` names the agent of a resumed process that is still running, instead of always saying Codex.
- **`reins tui` panes stay even.** Each new session, log or terminal spreads the panes on the right evenly again
  instead of halving the newest one: up to three in one column (or one row with `d`), four to eight in two. Closing
  a pane evens out the rest.
- **TUI keys that no longer collide** with the shell and Claude Code (most of all on a Mac with Option as Alt):
  fullscreen is now `Alt+z` instead of `Alt+f`, and `Alt+d` is gone; leave with `Alt+q`, then Enter.
  `Alt+Shift+arrows` (or `Alt+Shift+h/j/k/l`) moves the focused pane. The guide lists the Option-as-Alt setting
  for Terminal, iTerm2, Ghostty, WezTerm, Alacritty and Kitty. A screen that is already running keeps its old keys
  and layout until it is ended (`Alt+q`, Quit) and started again.

## 0.15.9 — 2026-12-12

- Reports a session sends to Telegram now show their Markdown formatted: headings, lists, tables, code blocks and
  formulas, instead of raw `#`, `**` and `|`. The bridge sends them as Telegram rich messages (Bot API 10.1), up to
  32 768 characters each. Text Telegram will not render arrives as plain text as before. Reins' own notices in the
  chat stay plain.

## 0.15.8 — 2026-12-12

- An Antigravity session no longer stays locked after a headless resume. To deliver to a closed conversation, Reins
  runs `agy -p` and keeps the conversation to that run until it exits, but `agy -p` exits only once its background
  commands end. One that never ended kept the conversation locked for good: its window would not open in `reins tui`
  ("finishing a headless Reins turn") and every later message waited. Now a run still going five minutes after its
  ACK is ended.
- `reins wait` no longer leaves an open window because the window seemed gone for a moment. Antigravity lets go of
  its presence lock briefly when it reconnects, and one look was enough for the wait to decide the window had
  closed, leaving nobody listening while the daemon kept messages for the window. It now looks twice, and if it
  still leaves, it tells an agent reading this in an open window to start the wait again.
- `reins send` says when the recipient's Antigravity window is open but no `reins wait` is running in it, for
  example after a turn ended on a used-up quota. The message then waits until a wait starts
  there or the window closes.

## 0.15.7 — 2026-12-11

- Messages and callbacks no longer get stuck at a Claude Code window after you interrupt a turn. Reins delivers to
  an open window through its hook, which Claude Code started only on `SessionStart` and `Stop`. `Stop` does not run
  when you press Esc during a turn or the turn ends on an API error, so after such a turn nothing in the window was
  listening. The daemon still saw the window open and would not resume the session beside it, so everything sent to
  it waited ("the original session is open in a window ...") until you typed there again. The hook now also starts on
  `UserPromptSubmit` and `StopFailure`, so a window always has it running after a turn ends, however it ends. Run
  `reins setup` once after upgrading.
- The session list in `reins tui` no longer jumps. It was rebuilt every three seconds, which scrolled it back to the
  top, and it re-sorted running sessions first on every refresh, so a session moved (with its folder) each time it
  started or stopped, for example during a short headless resume. Now the list is redrawn only where something
  changed, keeps its scroll position, and keeps each row where it was while the panel is open. New sessions appear
  at the top; pinning still moves a session to the top.

## 0.15.6 — 2026-12-10

- Fixed a loop that could fill a disk. To deliver a callback to a closed Claude Code session, Reins brings it up as
  a background session. When Claude started a copy under another id instead (as it does when it thinks another process
  has the session), Reins removed the copy and tried again 10 seconds later, without limit. Each copy left a full
  transcript in `~/.claude/projects`. On one machine this created about a thousand copies an hour and used about
  290 GB. Now Reins tries a background resume of a session at most once every three minutes, counted before Claude
  runs. After a copy, the callback goes to a headless resume instead.

## 0.15.5 — 2026-12-09

- A session waiting on a dialog no longer leaves you guessing why nothing arrives. While a Claude Code session waits
  on a permission prompt, a question or any other dialog, its turn does not end and nothing Reins delivers gets in;
  with its TUI pane closed (Alt+x) nobody saw it, and the backlog only poured in once the pane was reopened and the
  dialog answered. The TUI now marks such a session "needs you", `reins send` says the message is held there, and
  after a minute the Telegram bridge bound to the session is told, with the question and its options for a choice
  dialog. Run `reins setup` to install the small hook that records the questions.
- Teams are now yours to set, and Reins records them. `reins team assign helper --to lead` makes `lead` the
  coordinator of `helper`, even across paired machines (`helper@gpu1`); `reins team release` and `reins team show`
  undo and list it. The Reins screen's session menu and your paired Telegram chat (`/assign`, `/release`, `/team`)
  do the same; agents cannot. Reins marks a message as the coordinator's when it is delivered, so a collaborator
  trusts only its direct coordinator, not whoever its first prompt named. Teams can nest, loops on one machine are
  refused, a lead with members cannot be renamed away, and every change is announced to the sessions it concerns.
- `reins session start NAME --agent claude|codex|pi|agy --task TEXT` starts a named session on a task; it shows in
  the TUI at that address. Run in a named session, that session becomes its coordinator, as with the TUI's "Start a
  collaborator". From a plain shell it works on its own task for you. Claude Code starts in the background; the
  others run in a pane of the Reins screen, so `reins tui` must be running.
- A session no longer opens a dialog where nobody can answer it. Reins refuses choice dialogs and plan mode for a
  Claude Code session that has a coordinator (it asks the coordinator) and for any Claude Code session your user
  reaches through a Telegram bridge (it asks there with `reins send me@BRIDGE`); a session with no coordinator may
  still open one at the terminal. Every skill carries the rule for all harnesses.
- `reins send NAME --expect-reply 2h` (and `reins reply`) reminds the sending session once if no answer has come
  back by then, saying what became of the message. It works on this machine, across paired machines and through a
  Telegram bridge; only the sender's machine keeps track of the wait.

## 0.15.4 — 2026-12-06

- What you write in your paired Telegram chat counts as your own: a yes there is your approval, and agents no longer
  ask you to repeat it at the terminal. Only an action the harness itself blocks (Claude Code's auto-mode check, say)
  still needs the terminal or an allow rule.
- A request from another agent that fits the work you gave a session in this project counts as authorized, so
  partners no longer stall on routine reviews, reruns and fixes. Work outside the project, deleting what the session
  did not make, spending, publishing, credentials and permission settings still need you, and a message never
  widens a session's permissions.
- Run `reins setup` after upgrading: the skills carry the new rules.

## 0.15.3 — 2026-12-03

- Pair through a shared directory that only a machine in between sees: `reins link connect --dir PATH --via HOST`
  reads and writes the pair's mailbox in PATH on SSH host HOST, and the other machine joins with the plain
  `--dir PATH --code CODE`. Messages then go straight to `name@machine` with no relaying session on HOST, which
  only stores the files and keeps no key. HOST needs a Reins with this change (`_link-box --dir`).

## 0.15.2 — 2026-11-30

- Telegram bridges carry photos and files both ways. What you send the bot (up to 20 MB) is saved on this machine
  and the message names its path for the agent to read; a session sends a picture or a file with `--attach FILE`
  on `reins send` or `reins reply` (up to 50 MB, repeatable), shown as a photo when it is an image. Voice, video and
  stickers are not passed on yet. Attachments are removed with their messages.
- Join from an image: `reins link connect --dir DIR --standing` on a main machine hands out a join code; run
  `reins link connect --dir DIR --code CODE --on-start --as 'gpu-{n}'` in a container and commit it. Every copy of
  that image pairs with the main machine by itself when it starts and gets the next name (`gpu-1`, `gpu-2`; the
  default rule is `node-{n}`), each with its own identity; a restart or a volume keeps the name. `REINS_NODE_NAME`,
  `REINS_LINK_CODE` and `REINS_LINK_DIR` change the name, the code and the directory's path at start. `reins link
  list` says how joining goes and why not when it does not. Copies message the main machine, not each other.

## 0.15.1 — 2026-11-30

- Reach a session from Telegram: `reins bridge telegram --token-file FILE --to SESSION` connects a bot, you pair
  your chat with a one-time `/pair` code, and what you send the bot reaches that session (starting it if it is
  closed) as a message from you; the session writes back with `reins send me@<bridge>` or `reins reply`. Works for
  every harness, needs no harness channel feature, polls Telegram outbound only and listens on no port. One bot per
  session; anyone but the paired chat is ignored. `reins bridge list` shows each bridge and why it does not get
  through when it does not.
- The messaging guide's security section had lost its heading in 0.15.0; it is back.

## 0.15.0 — 2026-11-28

- Sessions on two machines can message each other: pair them once with `reins link connect HOST` (over SSH, run on
  the machine that can connect; one direction is enough) or `reins link connect --dir PATH` (a directory both see,
  with a one-time pairing code), then send to `name@machine`. Replies, the inbox, states and limits work as on one
  machine, with one more state, `forwarded`, and a message from another machine starts a closed session as a local
  one does, so work across machines runs unattended (`reins link connect NAME --wake never` on the receiver turns
  that off for one machine). Every file between the machines is signed with the pair's key. `reins link list` shows
  paired machines, their sessions and errors; `reins link remove` unpairs. Reins still listens on no port. When a
  machine cannot be reached, `reins send`, `reins link list` and `reins status` say since when, the likely cause
  (host down, login refused, Reins missing, shared directory not mounted, ...) and what to do; the message goes by
  itself once it is back.
- `reins send A B C@machine` sends one message to each, or to none if any cannot be sent.
- Google Antigravity CLI (`agy`) support. `reins run` in an Antigravity conversation binds it through
  `ANTIGRAVITY_CONVERSATION_ID`. With a window open, a background `reins wait` wakes the same conversation, even
  when it sits idle; once no agy process has the conversation open, the daemon resumes it with `agy --resume -p`,
  and it never resumes one beside an open window. `reins setup --with-agy` installs the skill in
  `~/.gemini/config/skills`; `reins send` reaches Antigravity conversations too, and `reins tui` lists, opens and
  starts them. A headless resume may ACK, reply and send, never start new work, and a conversation agy no longer
  has is never resumed (agy would start a new one). Antigravity does not run as a child agent yet, and on Windows
  callbacks arrive only through `reins wait`.

## 0.14.6 — 2026-11-24

- `reins tui` explains selecting and copying: a drag in a Claude Code, Codex, Pi or terminal pane is already copied
  when you let go, and a `Ctrl+C` after it goes to the program in the pane. The panel's text does not select;
  Shift+drag (Option in iTerm2) uses the terminal's own selection everywhere. In the hint pane and the TUI guide.
- Agents remember they can message other sessions: the Reins skill's description now covers `@name`, "tell / ask
  the other session" and partner sessions, so the skill comes up for them, and it asks a session with a partner to
  report when it finishes, gets stuck or changes something the partner relies on. A collaborator started from
  `reins tui` is told the same in its first prompt.
- Message limits are higher, so a working conversation between two sessions no longer stops early: 30 replies in
  a row (was 8), 300 messages in a thread (was 100) and 120 messages an hour between two sessions (was 60). The
  per-minute limits that stop a runaway loop are unchanged; `~/.reins/link/config.yaml` still overrides any of them.

## 0.14.5 — 2026-11-23

- `npm install -g harness-reins` now works on macOS (Apple silicon and Intel) and Windows x64 as well as Linux x64,
  with no Python needed. The macOS package includes Zellij and the panel for `reins tui`.
- When a callback cannot be delivered because of an error inside Reins, `daemon.log` now says what the error was;
  before, it showed only "exited with 127".

## 0.14.4 — 2026-11-23

- macOS: `reins setup` reloads a running coordinator in place again. With a python.org or Homebrew Python it
  restarted the coordinator every time since 0.13.1, because `ps` shows such a Python under its app's path.
- The full test suite passes again on Linux, macOS and Windows, with Python 3.9 and 3.12.

## 0.14.3 — 2026-11-21

- `reins owner <task-id>` tells you which session started a Reins task, by that session's name in the Reins
  address book, with how long the task has run and when its log last moved. With no task id it lists every task
  that has not ended, the longest-quiet first, so you can see whose job holds a resource and ask them with
  `reins send`.
- `reins stop <task-id> [-m "why"]` stops a Reins task on purpose: its processes end, including ones it detached,
  and a task still waiting to start never starts. The session that started it is told you stopped it and not to
  run it again. Linux tasks run by systemd or screen, Docker included.

## 0.14.2 — 2026-11-20

- `reins tui`: sessions are grouped by directory, each folder on its own row with its sessions indented under it.
  A session shows the Reins address you gave it beside the title its harness gave it, so two sessions with similar
  automatic titles are told apart. `n` names a new Claude Code or Pi session as it starts (`<folder>-<harness>`
  unless you type another); a folder's row offers a new session or a terminal there.
- `reins tui`: a session that cannot open, such as a Claude Code session open in another terminal, now says why in
  a flashing window instead of one line at the bottom of the panel; so does any other action that fails.

## 0.14.1 — 2026-11-19

- `reins tui`: Start a collaborator... in a session's menu starts a Claude Code, Codex or Pi session to work with
  it, in one step. Both get Reins addresses if they have none, the new one starts knowing its partner (and a first
  task, if given), and the original is told how to reach it. Before, this took a new session, two names and a
  message by hand.
- `reins tui`: `Alt+r` goes back to the panel, and opens it again on the left when its pane was closed. Panes
  already open keep running and move to its right; before, getting the panel back meant ending the screen.

## 0.14.0 — 2026-11-18

- `reins tui`: one terminal for every Claude Code session on the machine, with the tasks, goals
  and messages they started. Sessions open in Zellij panes beside the panel in Claude Code's own
  interface (`claude attach`), and a closed session is resumed in the background first, so nothing
  forks. `reins tui <id>` opens a session by its id or by the id of a task it started. The npm
  package includes Zellij 0.46.0 and the Textual panel; with pip, install `harness-reins[tui]` and
  Zellij. Not on Windows. The panel keeps its width while panes open below or beside each other
  (`d` switches), `t` opens a terminal in a session's directory, and its top line shows what
  `reins doctor` finds.
  Zellij's modal Ctrl keys are replaced by a few Alt keys, so Ctrl keys reach Claude Code.
  A click selects a row and a double click or Enter opens it; repeat clicks while a pane opens are ignored.
  A right click (or `o`) on a session opens its menu: open below or to the right, fork into a new
  session, terminal, message, pin to the top, copy, add or rename its address, copy its Claude
  session id, stop, and archive (`a` shows archived sessions; one comes back when it has work again).
  A copy also shows the copied text in a small window, to copy by hand in terminals that ignore
  clipboard writes from programs (macOS Terminal, the terminal in Claude Code Desktop).
  `Ctrl+Q` in the panel leaves or ends the screen (for Mac terminals that do not send Option as Alt),
  `reins tui` offers to start the screen again when its panel was closed and says so when run inside
  it, and Zellij's own right-click menu is off. `Alt+q` asks before ending the screen with Detach
  preselected, so Enter alone leaves it running.
  Session panes keep a title with the session's address and name instead of Claude Code's own.
  Codex and Pi sessions are listed and open too, each in its own interface: a Codex thread through
  Codex's shared app-server daemon (`codex resume --remote`), so the pane, Codex Desktop over SSH
  and the daemon share one thread; a Pi session under `reins pi`. `n` asks which harness to start,
  Codex threads fork from the menu, and DeepSeek Harness sessions Reins knows are listed for
  messages and tasks. The Agent column sits beside Where.
  Its Zellij keeps its session index in a local temporary directory, so a `~/.cache` on a network
  filesystem (JuiceFS, NFS) cannot stall it; a Zellij that never answers is stopped with a message.
- A Codex callback for a thread loaded on the Codex app-server daemon (open in the Reins panel,
  Codex Desktop over SSH, or `codex resume --remote`) starts as a new turn in that thread on the
  daemon, instead of a headless `codex exec resume` that would write the same thread a second time.
  The turn keeps the thread's own settings and adds only the Reins queue and address book as
  writable folders, so the ACK needs no approval. Messages and Codex Desktop callbacks for a loaded
  thread arrive the same way (handed over once, never re-sent), so a Codex peer can `reins reply`.
  A read-only thread gets the callback through `codex queue`; a thread that is not loaded keeps the
  headless resume, and messages for it still wait in its `codex queue`.
- Fixed: with the daemon's default resume timeout (no limit), a `codex-queue` or App Server callback
  crashed after writing its receipt and was reported as an unknown outcome.
- A callback for a closed Claude Code session brings it up as a Claude Code background session
  (`claude --bg --resume`) under the same id, and the Reins hook delivers into it. You can look in
  with `claude attach` at any time without forking the conversation. On Linux, Claude Code's
  background daemon starts in its own systemd scope, so a Reins restart or a closed SSH login does
  not stop it. Older CLIs, untrusted directories and setups without the hook keep the headless
  resume. `REINS_CLAUDE_BACKGROUND=0` turns it off.
- `reins setup` allows `reins ack`, `reins goal check` and `reins goal ack` in Claude Code's
  `permissions.allow`, so auto mode no longer refuses an ACK in a session nobody watches. Nothing
  broader is allowed. `reins install-claude-hook --remove` removes the rules again.
- A headless Claude resume hands the session over when a window opens it, for example a
  `claude --resume` to look at progress. It takes no more callbacks, closes its input so it ends
  after the turn it is in, and later callbacks go to the window. If that turn was still running
  when the window opened, or ended just before Reins noticed the window, the window gets a note with
  how it ended, since the window loaded the conversation before it did. Before, the resume kept taking work beside the window and the
  session forked further.
- `reins setup` and template registration wait up to 30 s for another one holding the registration
  lock, and then stop with an error that names the lock file, the process that took it and whether
  that process still runs, instead of a traceback. After one such wait, setup tries the remaining
  agents' skills once each instead of waiting again. The lock file now records its holder. A leftover
  lock file was never the problem by itself: the lock is released when its process exits.
- `reins log` follows only when its output is a terminal. Piped or captured output, such as an
  agent's tool call, gets the lines and returns instead of waiting for the task to end.

## 0.13.3 — 2026-11-11

- `reins log <id>` prints a task's output and follows it like `tail -f`, then exits when
  the task ends. A unique prefix of the id or a callback id such as `<id>-c1` works;
  `-n` sets how many lines to start with, `--all` starts from the first line, and
  `--no-follow` prints them and exits.

## 0.13.2 — 2026-11-09

- A Claude Code window that gets a new session id while it stays open keeps its
  results. `/clear` does this, and a context continuation was seen doing it on another
  machine. Work submitted before stayed bound to the old id, so Reins took the session
  for closed and resumed it headless beside the window: a copy handled the result and
  edited shared files while the window heard nothing. The daemon now watches each
  window process and sends queued callbacks and goal reminders to the id it has now,
  with a note saying where they came from. `/resume` into another conversation does not
  count as a move. Once the window has closed, a result nobody acknowledged goes to the
  conversation that can use it: the continuation, or the old id of a cleared session.
- `reins setup --force` also refreshes a Pi or DSH skill it installed earlier. It only
  refreshed Claude Code's and Codex's, so an upgrade left the others on old text.
- `reins run` and `reins agent` suggest a goal when the session has run another job
  before and has no active goal. It is one line on stderr and nothing is started for
  you.
- The description of every agent's skill now asks for a goal on work of several steps,
  so an agent sees it before opening the skill.
- The Claude Code skill no longer presents `reins wait` as the way to get a callback.
  Where the hook is installed there is nothing to start, and the output of `reins run`
  says which applies.

## 0.13.1 — 2026-11-06

- `reins setup --now` restarts the daemon when the service now runs a different
  command, as after an upgrade into another installation or with new daemon flags.
  A reload re-executes the running daemon's own interpreter and arguments, so
  upgrading to 0.13.0 and running `reins setup` kept the old installation and the old
  `--resume-timeout 3600`. Linux compares the running process with the unit, macOS
  with the LaunchAgent. While a callback is being delivered the daemon is not
  restarted: Linux setup says so and leaves it, macOS reloads it and asks you to run
  `reins setup --now` again later.

## 0.13.0 — 2026-11-06 (tagged; publish 0.13.1 instead)

- A callback that comes due while a headless Claude Code resume is running now goes
  into that process through Claude Code's streaming input, instead of waiting for it
  to exit. There is still one process per session and no fork. Verified with Claude
  Code 2.1.318 on Linux.
- A long resume no longer holds up other sessions, or the daemon's own work: each
  resume runs on its own. Up to eight wait for their ACK at once (`--max-resumes`, 0
  for no cap), so a burst of results does not start a model session for each at the
  same moment; the rest wait for a slot. A resume that has ACKed and works on takes no
  slot, and ACKed callbacks are still finished at once.
- Resumes have no time limit by default, for Codex and Pi as well as Claude, so
  unattended work is not killed at one hour. `--resume-timeout` still sets a limit.
  A service installed earlier keeps its limit until `reins setup` runs again. Waiting
  for a Pi or Codex process that Reins did not start still gives up after one hour.
- A streamed Claude resume that stops making progress is ended and retried: no stream
  event for 30 minutes while it waits on the model or fails to exit after its input
  closes, or 4 hours while a foreground tool runs (`--resume-stall`, 0 to turn it off).
  A background task may run quiet as long as it needs. Codex and Pi resumes, and a
  Claude CLI too old for streaming input, have no such check; give them
  `--resume-timeout` if one can hang.
- A callback that went into a resume without being ACKed is due again as soon as that
  resume ends, rather than after 30 minutes. The same holds for one the hook or
  `reins wait` showed to a window that then closed. The daemon checks for an open
  window again just before it resumes, so a window closed and reopened in between
  is not forked.
- The hook raises a callback that stays unACKed in an open window again after 30
  minutes, at most twice.
- A background `reins wait` whose window has closed exits within seconds. Before, a
  shell left behind by the window kept it alive, its lock kept the daemon from
  resuming the session, and the callback reached no one.
- The Claude Code skill forbids starting long work with `nohup ... &`, `setsid` or
  `disown`, which nothing tracks: such a job ends unseen.
- Claude Code stops a hook after a week, and only the window's next turn starts it
  again. The hook now leaves before then: if a task from that session is still running,
  it has an active goal or it has a name, it wakes the window once with a note that needs no reply,
  which starts it again; otherwise it exits quietly.
- A goal's 3-hour inactivity reminder now reaches the session the way its job results
  do: a Codex Desktop thread through its queue, a Pi session through its channel. It
  always used the CLI route, which an open Desktop thread refuses. Goals started
  earlier keep the CLI route.
- The skills ask agents to start a goal before the first job of any request that needs
  several jobs or turns, or runs unattended, and Codex and Pi now explain goals at all.
- `reins status` lists failed callbacks too, with the retry and cancel commands. They
  are where automatic delivery gave up, and were hidden before.
- `reins run` and message envelopes no longer ask for `reins wait` where the hook is
  installed and the session is an open window.
- Windows: a read of a task or callback record that lands while it is being replaced,
  and a replace that lands while it is being read, are retried for up to 2 seconds
  instead of failing with `PermissionError`.

## 0.12.0 — 2026-11-05 (tagged, not published to npm)

- DSH is a native callback parent and child worker. `DSH_SESSION_ID` binds the
  exact conversation, `reins wait` runs as a DSH background job, and its job
  completion notification wakes the live session. DSH callbacks are live-only:
  the desktop preset cannot be resumed by `dsh --profile headless`, and Reins
  never opens a second writer, so an unclaimed callback stays queued until the
  same session waits again.
- `reins agent dsh` runs `dsh --profile headless` with the prompt on stdin and
  captures the final answer from stdout. It strips the parent DSH markers and
  keeps provider credentials. DSH children write no `report.json`: the headless
  sandbox cannot reach the task directory and has no approval channel.
- `reins setup --with-dsh` installs the focused DSH skill under
  `${DSH_HOME:-~/.dsh}/skills/harness-reins` and records `--dsh-bin` for the
  coordinator. `install-skill --target dsh` and `install-skill --target all`
  include DSH; `reins doctor --agent dsh` explains the live-only route.
- DSH sessions can use the messages from 0.11.0: `reins wait` delivers them, and
  `--wake resume` starts nothing and tells the receiver why.
- Real DSH sessions are verified on macOS desktop and on Linux (`dsh` 0.2.1-rc.5,
  ACP and web UI). Windows has unit tests only.
- A message now reaches a Claude Code session or a `reins pi` session the way a job
  result does: with nothing listening, the session is resumed headless to handle
  it, which costs model usage. `--wake never` starts nothing. Codex stays on its
  queue by default, since Reins cannot tell an open Codex from a closed one;
  `--wake resume` still resumes it. Other Pi sessions get it when they reopen, and
  `--wake resume` no longer fails on them. The per-thread resume limit is gone,
  along with `thread_resumes`.
- A live session that just registered, sent a message or received a batch gets 2
  minutes to start `reins wait` before a resume is tried next to it.
- An open Claude Code window is no longer forked. While a live process has the
  session open, the daemon does not resume it, for job results as well as messages;
  it does so once the window closes. This changes job results: without a hook,
  channel or waiter, one now waits for the window instead of being handled beside it.
- `reins setup` adds a Claude Code hook that delivers into the open window and wakes
  it when idle, with no `reins wait`. Verified in the terminal with Claude Code
  2.1.318 and in the desktop app (Linux over SSH, CLI 2.1.309): results and
  messages reach the open window within a second, with no headless resume and no
  fork. Resuming a closed desktop session has not been tested yet.
  `--no-claude-hook` skips it; `reins install-claude-hook [--remove]` manages it.

## 0.11.0 — 2026-11-03

- Sessions on one machine can now message each other, across Codex, Claude Code
  and Pi. Name a session with `reins session register NAME`, then use `reins send`,
  `reins reply` and `reins inbox`. A message is durable, belongs to a thread, and
  shows what happened to it (`queued`, `published`, `acked`, `failed`, `unknown`,
  `expired`). See the new messaging guide.
- The same rule on every harness: a message never starts a process unless the
  sender asks with `--wake resume`. A busy session gets it when it can take it. A
  closed session gets it when it next opens: Codex holds it in its queue, Pi and
  Claude Code keep it in the inbox. In Claude Code, `reins wait` now also delivers
  messages.
- Agents cannot run up a bill talking to each other. Replies in a row, messages
  per thread and per minute, and messages per hour between two sessions all have
  limits, set in `~/.reins/link/config.yaml`. At a limit the command refuses, the
  agent is told to stop, and a person sees an alert in `reins status`,
  `reins message alerts` and `reins doctor`.
- Message text stays out of the model's envelope and is marked as written by
  another agent, so it cannot pose as Reins or as the user. Subjects and names are
  validated, and only the receiving side generates the ACK command.
- A headless resume can now also write to `~/.reins/link`, so a resumed session
  can answer messages from inside its sandbox.
- Multi-machine messaging is designed but not included: `name@machine` is refused
  with a clear error. The direction and the contributor rules are in
  `docs/design/link-protocol.md` and `CONTRIBUTING.md`.
- Upgrade note: run `reins setup --force --enable --now`. It restarts the
  coordinator and updates the skills, so agents learn the new commands. Open
  sessions read the updated skill the next time they load it.

## 0.10.1 — 2026-11-02

- `reins setup` no longer generates the Codex Desktop launcher on macOS or
  Windows, and the shared Core behind it is gone. Open Desktop normally; callbacks
  use `codex-queue`. An old launcher now prints this advice and exits, and setup
  names any leftover launcher files you can delete.
- A saved `--callback-mode desktop` callback keeps its result. On macOS and
  Windows it is held in failed with the exact command to move it: `reins retry
  --id ID --callback-mode codex-queue`. The task is not run again. On Linux these
  records keep delivering through the local App Server socket.
- New work cannot select `--callback-mode desktop`; the error points to
  `codex-queue`. `reins desktop`, `--desktop-app`, `--desktop-launch-mode` and
  `reins-desktop-core` are removed. `--no-desktop-launcher` is accepted and ignored,
  so existing install scripts keep working.

## 0.10.0 — 2026-11-01

- Codex Desktop callbacks work on a normally started Desktop. `auto` now selects
  the new `codex-queue` route, which publishes once through the public
  `codex queue --thread --message` command; the running Codex picks the message
  up by itself, including when the chat is busy. No launcher, private MCP pipe
  or `--resume` is involved. The shared Core launcher and `--callback-mode
  desktop` remain only for records that already use them.
- A queued callback stays pending until the chat ACKs and is never sent twice
  automatically. A missing ACK does not hold back later callbacks for that chat,
  and `reins status` shows what is waiting.
- If `codex queue` reports an error, the callback can be repaired with `reins
  retry`. A killed command or an unreadable response is an unknown outcome and
  is not retried. The command runs with the submitting session's environment, so
  a service coordinator whose PATH lacks `node` can still run an npm Codex.
- New opt-in `--callback-mode app-server --app-server-socket PATH` sends native
  tool output to a thread already loaded on an explicit App Server (macOS/Linux).
- Upgrade note: restart the coordinator with `reins setup`; an older one leaves
  `codex-queue` records untouched rather than misrouting them.

## 0.9.3 — 2026-10-30

- `reins wait` and the `reins claude` channel work on Windows. Registering a
  live waiter locked a staging file and then renamed it into place; Windows
  cannot rename (or delete) a file held open with share mode 0, so every wait
  failed at start with `PermissionError: [WinError 32]` and callbacks only
  arrived through a headless resume after the session closed. On Windows the
  waiter file is now created already locked under its final name, and it is
  closed before it is deleted.
- The Pi extension resolves a `REINS_PI_CHANNEL_ROOT` that is reached through a
  symlink, or does not exist yet, the way Reins does. It used the path as
  given, so the owner record it wrote never matched the route Reins froze in
  the callback ("Pi callback owner does not match the bound session") and Pi
  callbacks could not be delivered live. Existing Pi processes pick up the
  fix after `reins setup` reinstalls the extension and Pi reloads.
- The Pi, template and channel tests no longer assume the temporary directory
  has no symlinks in its path; on macOS `/var` leads to `/private/var`. The Pi
  live-callback tests now run through a symlinked directory on every platform.
- The `reins claude` channel recognizes its opt-in on Windows. It reads the
  parent Claude process's command line from `/proc` or `ps`, neither of which
  exists on Windows, so it never pushed a callback there; it now asks CIM
  (`Win32_Process`) through PowerShell.
- Claude desktop CLI paths (the macOS bundle, the SSH-session `ccd-cli`) are
  recognized with Windows path separators too.
- The whole CI matrix passes for the first time: Linux, macOS (with real
  launchd), Windows (with Task Scheduler and the native coordinator lifecycle)
  and the container job. Cleared test environments keep a Windows home
  (`USERPROFILE`), POSIX-only expectations (paths, shell quoting, mode bits,
  newline translation, case) follow the platform, and stale fixtures were
  repaired: coordinator programs that never imported the module they called,
  a launchd test reading the pre-`reins.result/1` exit code, a container test
  expecting the pre-canonical-launcher daemon command, and a stderr file left
  open while its directory was removed.
- Known limitation: on native Windows, input piped into `reins run` (a heredoc
  script) is not handed to the task yet; its test is skipped there.

## 0.9.2 — 2026-10-29

- The live-waiter reservation from 0.9.1 applies only to a submission made
  from inside the session it targets (`CLAUDE_CODE_SESSION_ID` equals the
  bound session). 0.9.1 also held callbacks for 120 s when a script named a
  Claude session with `--session` from outside it, where no waiter will ever
  start; the npm package smoke test caught the delay.

## 0.9.1 — 2026-10-29

- A Claude Code session no longer gets a headless twin when a task ends before
  the session has started `reins wait`. `reins run` returns first and the
  waiter starts a few seconds later; a task that failed at once (for example a
  Codex child refusing a directory outside git) queued its callback in that
  gap, the daemon saw no waiter and ran `claude -p --resume` on the session
  that was still open. A submission from a live session now reserves its
  callbacks for the waiter for 120 s (`REINS_CLAUDE_WAIT_GRACE_SECONDS`, `0`
  turns it off); a session that closed before waiting is still resumed after.
- `reins wait` no longer hangs while the daemon resumes its session headless.
  A waiter started inside that resume can claim its own session's callbacks
  (the daemon sets `REINS_RESUMED_TARGET`), where it used to wait on the lock
  held for its own process. A waiter elsewhere prints which callback went to
  the headless resume and exits 4 instead of waiting in silence, and a
  `--task` waiter returns once that task's callback is ACKed even while the
  resume that ACKed it is still running.
- `reins agent codex` passes `--skip-git-repo-check`, so a child given a
  `--cwd` outside a git repository runs instead of exiting within a second.

## 0.9.0 — 2026-10-26 (Harness Reins)

- Rename Agent Traffic Control (ATC) to Harness Reins: a harness for your
  harnesses. Codex, Claude Code and Pi are harnesses; Reins dispatches work to
  any of them and brings the result back to the session that asked.

  | | ATC 0.8 | Reins 0.9 |
  |---|---|---|
  | command | `atc` | `reins` |
  | npm | `agent-atc`, `@agent-atc/linux-x64` | `harness-reins`, `@harness-reins/linux-x64` |
  | Python | `agent-atc`, `import agent_atc` | `harness-reins`, `import harness_reins` |
  | state | `~/.atc`, `ATC_*` | `~/.reins`, `REINS_*` |
  | service, skill | `agent-atc` | `harness-reins` |
  | records | `atc.callback/1` … | `reins.callback/1` … |
  | envelope | `[atc]`, `atc-compact/1`, `[atc-status]` | `[reins]`, `reins-compact/1`, `[reins-status]` |

  Record structures are unchanged; only the names move.
- `reins migrate` retires ATC as well as Long Task Callback. Each generation
  moves on its own: one that still has callbacks to deliver or tasks running is
  reported and left alone, so a busy LTC no longer blocks an idle ATC.
  `--only atc|ltc` moves one. ATC's systemd drop-ins (such as a
  `NoNewPrivileges=no` override) are copied to `harness-reins.service.d`, and
  its `experts.yaml` moves to `~/.reins` with the `reins.experts/1` schema.
  State directories are archived, never deleted. A callback that is already
  acknowledged but still filed under running does not count as live work.
- `reins setup` restarts the coordinator instead of hot-reloading it when the
  running process lacks something only a restart applies: a changed
  `NoNewPrivileges` (so `--allow-privilege-escalation` takes effect at once) or
  `Environment=` lines such as agent binary paths and PATH. While callbacks are
  being delivered it leaves the daemon alone and says what to restart; `reins
  doctor` reports `coordinator_restart_required`.
- `reins doctor` looks for the callback agent CLI where the coordinator unit
  records it (`--codex-bin`, its PATH), not on the shell's PATH.
- Runs on Python 3.9 as declared: a module evaluated `str | None` at import,
  and before 3.12 argparse could not parse `reins agent continue|fork|expert
  <name> --name … -- <prompt>`.
- The Codex skill and troubleshooting cover resumed Codex turns that need the
  same permissions as the first one (`--sandbox-mode`, `--approval-policy`,
  `REINS_SANDBOX_MODE`, `REINS_APPROVAL_POLICY`).

## 0.8.2 — 2026-10-16

- `atc doctor` and `atc setup` honor systemd drop-ins (`<unit>.d/*.conf`,
  applied in filename order) when checking agent CLIs against
  `NoNewPrivileges`. 0.8.1 read only the unit file and reported
  `agent_cli_blocked_by_service_sandbox` on machines where a drop-in had
  already turned the hardening off, although resumes worked.

## 0.8.1 — 2026-10-16

- `atc setup` (systemd) and `atc doctor` start each agent CLI recorded in the
  unit with `--version` under the unit's `NoNewPrivileges=yes`
  (`systemd-run --user --wait --pipe`). A CLI that only fails with it, such
  as a launcher that re-executes through sudo, is reported as
  `agent_cli_blocked_by_service_sandbox` with the binary and its stderr line,
  instead of doctor saying ready while every headless callback fails.
- `atc setup --allow-privilege-escalation` (and `install-systemd`) writes the
  unit without `NoNewPrivileges=yes` for such launchers. The hardening is kept
  by default and doctor never adds the flag on its own unless the installed
  unit already opted out.
- A headless resume runs with the environment of the session that submitted
  the work. `atc run`, `atc agent` and `atc done` keep a private copy
  (`<queue>/environments/<callback id>.json`, mode 600) and the delivery worker
  starts `claude -p --resume`, `codex exec resume` and the like with the
  coordinator's environment overlaid by it, so model endpoints and keys set as
  variables, proxies and PATH reach the resumed session as they reach the task.
  Session markers (`CLAUDECODE`, `CLAUDE_CODE_SESSION_ID`, `CODEX_THREAD_ID`,
  Pi's session variables, Claude's entrypoint, service markers) never pass on,
  and the coordinator's `ATC_HOME` and lock directory win. The copy is removed
  once the callback is acknowledged, done or canceled; a failed callback keeps
  it for `atc retry`. Callbacks without a copy resume as before.

## 0.8.0 — 2026-10-16 (Agent Traffic Control)

- Rename Long Task Callback (LTC) to Agent Traffic Control (ATC). The command is
  `atc`, the package `agent-atc`, the Python import `agent_atc`, the state home
  `${ATC_HOME:-~/.atc}`, services and skills `agent-atc`, and the callback tag
  `[atc]`. Environment variables `CODEX_LONG_TASK_WAKEUP_*`, `LONG_TASK_WAKEUP_*`
  and `LTC_*` become `ATC_*`.
- Give every callback a root and a kind suffix: a task's completion callback
  is `<task id>-c1` instead of the bare task ID, an `atc done` callback gets a
  fresh root (`<root>-c1`), and goal reminders are `g-<goal id>-c<N>` with the
  ordinal reserved in the goal record. Generated goal IDs are 8 hex digits.
- Callback envelopes use `atc-compact/1`: `Result: exited 0 · 2h 3m 32s`
  folds the exit code and runtime together, a new `From:` line names who did
  the work (`run on systemd-user`, `agent claude, model …`, or an external
  job), and the ACK is one line. `atc ack` takes the callback ID positionally
  (`atc ack <id>`; `--id` still works) and the generated command names the
  queue only when it is not the default one.
- Callback records carry `schema: atc.callback/1` and a `requires` list of
  delivery capabilities (`deliver.cli-resume`, `deliver.codex-desktop`,
  `deliver.pi-steer`, `deliver.pi-follow-up`) instead of versions 1–4. A
  tower leaves a callback that needs an unknown capability untouched in the
  queue. Records without the schema are refused with a hint to run
  `atc migrate`.
- Task results are `atc.result/1`: `observed` holds what ATC saw (state,
  exit code, attempt, RFC 3339 times, backend, log), kept apart from `report`,
  the child agent's own claims. `atc agent` asks the child to write a JSON
  report to `$ATC_REPORT_FILE` (opt out with `--no-report`); it is validated
  and bounded, and the envelope shows it as `Report: … (claimed, unverified)`.
  A missing report never fails a task.
  Interrupted, launch-failed and unrecoverable tasks also get a result,
  with `observed.state` and the recovery reason; an observed exit is never
  overwritten.
- Callback and task records name their target as `{"kind": "session",
  "session": …}` and record who submitted the work in `origin` (harness,
  session, directory and binding source), replacing `target_source`.
- Add `atc migrate`: it shows the plan by default and changes nothing;
  `--apply` archives the LTC state directory unchanged and removes the old
  coordinator service, skills, Pi extension and shell hook. It refuses while
  LTC still has callbacks or tasks in flight (`--wait` waits for them).
- `atc setup` makes the running installation the canonical ATC: it writes
  `~/.atc/bin/atc` and `~/.atc/install.json` (a frozen build copies itself to
  `~/.atc/versions/<version>-<build>/`), points services and pasted ACK
  commands at that launcher, and other installations forward their commands
  to it. `atc --version` shows a build ID (a digest of the package, or the
  commit for release builds) and `atc doctor` reports a coordinator running a
  different build.
- Child agents are named nodes that keep their sessions. `atc agent continue
  <node>` reuses a finished child with what it learned; `atc agent fork <node>`
  branches from any finished node and sees exactly what it knew then. Each node
  forks its parent's session, so finished nodes never change. Names are
  required (`--name`) and compose along the lineage (`research/review`).
  `atc context list|show|archive` shows chains as summaries and never prints a
  raw session.
- Add expert agents: `~/.atc/experts.yaml` (`atc.experts/1`) names presets of
  harness, model, reasoning effort and instructions. `atc agent expert <name>`
  runs one; `atc expert list|show|export|import` manage the file, and export
  inlines instruction files so the file moves to another machine unchanged.
- Remove `--last`. ATC only resumes an explicitly bound session and never
  falls back to "the most recent session"; stored callbacks must name one.
- Remove the `codex-long-task-wakeup` command alias and the automatic adoption
  of `${CODEX_HOME}/long-task-wakeup` state. Moving from LTC will be an explicit
  `atc migrate`.
- Input piped into `atc run` (a heredoc script, `-- python3 - <<'EOF'`) becomes
  the task's stdin; without piped input a task reads an empty stdin and never
  waits on a terminal.
- When Claude Code runs without background tasks
  (`CLAUDE_CODE_DISABLE_BACKGROUND_TASKS`), `atc run` tells the agent to end
  its turn instead of running `atc wait`; ATC resumes the session with the
  callback.
- `atc agent continue|fork|expert` parse their options before the prompt
  (`--name` after the node name was folded into the prompt).
- Manual callbacks no longer report `callback_agent_unavailable`.
- The skills say that the command after `--` is argv, not shell code (use
  `bash -c` for sequences). The protocol notes that Claude Code's auto memory
  is shared by every session in a project, so a fork can see what later nodes
  saved there.

Entries below are from Long Task Callback and keep its original names.

## 0.7.1a2 — unreleased

- Move LTC's own state (queue, tasks, logs, callback hook, reminder policy,
  target locks) out of the Codex profile to `${LTC_HOME:-~/.ltc}`. On first run
  without `LTC_HOME`, an existing `${CODEX_HOME:-~/.codex}/long-task-wakeup` is
  moved there and replaced by a symlink, so installed services and queued
  callbacks that name the old path keep working. Codex Desktop launcher and
  bridge files stay in the Codex profile.
- Automatically deliver new live Pi callbacks through native steering, after
  the current tool-call batch and before the next model request; idle Pi starts
  a normal turn. Keep the existing CLI without delivery flags. Preserve older
  follow-up records, same-process ownership, cancellation and ACK rules; require
  a capable extension and use task v5/callback v4/mailbox v2 to prevent silent
  downgrade by older coordinators. Test receipt during a continuing tool loop
  using real Pi with a local provider, without paid model calls.
- Include measured task runtime in compact callbacks, for example
  `Duration: 2m 5.5s`, using recorded execution timestamps rather than callback
  delivery time. Keep the duration in the callback record across retries.
- Synchronize the MIT license and GitHub issue templates from `main`.

## 0.7.1a1 — unreleased

### Claude Code

- Add `ltc wait [--task ID]` for Claude Code only. Run in the background from a Claude Code session,
  it prints that session's unacknowledged callback when it is queued and exits, so Claude Code wakes
  the conversation that is actually open. While a waiter is alive the daemon leaves that session's
  Claude callbacks alone; after a live delivery it waits 30 minutes for the ACK before its normal
  retries. It refuses to run outside Claude Code and never touches other agents' callbacks. All
  Claude-specific logic lives in `claude_code.py`.
- Find Claude Code when `claude` is not on PATH (Claude desktop app, launchd/systemd services):
  standalone install locations, `CLAUDE_CODE_EXECPATH`, and the newest desktop-app bundle. A
  configured desktop-bundle path that disappears after an app update is rediscovered.
- Start headless `claude -p --resume` in the session's original directory, read from the session
  transcript, instead of the task's `--cwd`.
- Install a separate skill per agent: Claude gets a focused `SKILL.md` built around `ltc wait` plus
  the shared full skill as `REFERENCE.md`; the Codex skill does not mention `ltc wait`.
- `doctor`/health checks no longer report Claude as unavailable when only discovery finds it; the
  report gains a `claude_code` block describing the live and headless routes, and a Claude child
  backed only by the desktop bundle is reported as `child_agent_desktop_only`.
- `ltc run`/`ltc agent` from Claude Code print the exact background `ltc wait` command.
- Fix callback ACK commands when `ltc` is not on the worker's PATH: use the interpreter plus private
  entry point instead of a non-executable script path.
- Add `ltc claude [-- claude args]` (research preview): starts interactive Claude Code with LTC as a
  development channel. The channel server lives as long as the window, follows its current session,
  holds the session's live-watcher lock so the daemon never forks it with a headless resume, and
  pushes each callback into the session as a `<channel source="ltc">` event, even when it is idle.
  `ltc run` then skips the `ltc wait` hint and a stray `ltc wait` exits instead of duplicating the
  callback. Terminal CLI only; the desktop app keeps using `ltc wait`.
- On Linux, also find the newest nvm install (`~/.nvm/versions/node/*/bin/claude`) and the Claude
  desktop app's SSH-session CLI (`~/.claude/remote/ccd-cli/<version>`, source `desktop-remote`).
  The SSH CLI shares the host's `~/.claude` sign-in, so it is not treated as desktop-only; a
  configured path to it that disappears after an app update is rediscovered.
- Verified end to end on macOS with the Claude desktop app (launchd task, live wakeup, late waiter
  takeover from headless retries) and on Linux with the desktop app over SSH (`screen` task, live
  wakeup, daemon deferral while the waiter lives, daemon takeover without one, ACK). Windows not
  yet verified.

### Pi Agent

- Publishing a callback to a live Pi no longer blocks the daemon until the ACK. The delivery worker
  returns "published; awaiting ACK" (122) and the daemon keeps launching tasks and delivering other
  sessions' callbacks; the session's retained lease still orders its own callbacks, and `ltc ack`
  finalizes it. Each loop moves a published, unacknowledged callback to `failed` for manual
  recovery (never replay) when its Pi exits or closes the mailbox, the session is reopened by
  another process, or `--resume-timeout` passes; `last_error` says whether Pi had admitted it.
  Previously a live delivery held the coordinator for up to the resume timeout, delaying unrelated
  task starts.
- Give Pi its own installed skill (`${PI_CODING_AGENT_DIR:-~/.pi/agent}/skills/long-task-callback`):
  a focused `SKILL.md` about steered callbacks plus the shared reference as `REFERENCE.md`. The
  shared Codex/Claude skill no longer carries Pi-session instructions. `install-skill --target`
  and `setup --skill-target` accept `pi` and `all`; `setup --with-pi-extension` installs all three
  and `install-pi-extension` installs the Pi skill too. `doctor` checks the Pi skill and its repair
  command targets it.
- Add `docs/pi.md`.
- Add Pi Agent as a child worker with `ltc agent pi`, fresh nonpersistent text
  execution, submission-time environment/configuration and private result capture.
  Support Pi model/thinking overrides, per-Pi template defaults, executable
  selection via `LONG_TASK_WAKEUP_PI_BIN` and
  `doctor --operation agent --agent-worker pi`. Pi permissions/extensions follow
  its own noninteractive configuration; native Windows/macOS Pi launch remains
  unverified in this session.
- Deliver Pi callbacks to the original live process through a private mailbox and
  native extension message API; busy Pi defers until idle. Add
  `ltc install-pi-extension`, optional `setup --with-pi-extension`, and the managed
  `ltc pi` launcher that leases an absolute session file before startup. Only
  verified terminated managed owners permit print-mode recovery. Pin managed
  sessions; restart the launcher to switch/fork/reload resources. Freeze profile
  routes, reject ID/`--last` fallbacks, and retain unknown publication outcomes
  without automatic replay. Keep the existing ACK protocol. Separate ordinary
  online-only Pi from managed offline recovery and preserve personal settings.
  Ship isolated real Pi/local-provider tests; native Windows/macOS Pi is unverified.
- Add Pi-only `--system-prompt-file` and template `pi.system_prompt_file` defaults.
  Pass the snapshot to Pi's `--system-prompt` to replace its built-in base prompt
  while retaining normal project context, skills and appended instructions.
  Snapshot nonempty UTF-8 contents privately at submission; retain the source
  path for review and keep queued tasks independent of later source changes.
  Resolve CLI paths from the submitting shell and template defaults from their
  YAML directory; dry-run reports the source without creating task files.
- Add `ltc template register|list|unregister` for reusable child-task discovery.
  Accept optional YAML `worker`/`description` metadata and CLI overrides; copy
  templates and system prompts into the user template directory, generate short
  `ltc-NAME` routing skills and maintain an installed LTC skill's managed index.
  Pin each route to its installed absolute template path and emit Codex UI
  metadata. Preserve configuration/home overrides and unrelated skills/aliases;
  use standard Codex aliases only for the default Unix profile. Keep
  `setup --keep-skill` text unchanged. Unregister removes managed discovery files
  while retaining templates, prompts and extra user files, and refuses edited routes.

### Callback modes and Desktop

- Separate CLI, Desktop shared Core and manual callback modes; freeze the mode
  with each task and report callback capability separately from local readiness.
- Refuse new Desktop work before admission when its shared connection is
  unavailable; preserve external `done` results and explicit manual callbacks.
- Retain definite App Server ownership/bridge failures without blind retries;
  add callback-only `retry` with existing target/lease/ACK safeguards.
- Add an opt-in Mac Desktop launcher, private Unix peer PID/UID and creation
  identity verification, and Desktop-owned Core cleanup on stdio EOF.
- Generate Desktop launchers during standard `ltc setup` on both Mac and
  Windows, using the current profile and installed Python runtime. Ship launcher
  resources in the wheel, without a checkout, `.venv` or `examples` dependency.
  Mac produces `.command`; Windows produces `.cmd`, `.ps1` and private
  `desktop.json` settings through the common `desktop prepare|launch|status`
  commands. Retain existing selections and support `--desktop-app` and
  `--no-desktop-launcher` on both platforms. CLI setup and launcher generation
  remain available before Desktop is installed.
- Discover Windows Store Desktop through its manifest and select a matching
  Core dynamically. Save an explicit `--desktop-launch-mode package-context`
  choice; keep direct launch as the default without automatic fallback.
  `desktop launch --check-only` retains the suspended native creation probe;
  setup/prepare generate files without launching Desktop or running that probe.
  Store direct-launch error 5 and the experimental package-context limitations
  remain. This installation change has not received native Windows acceptance;
  earlier Windows callback success does not validate the new setup path.
- Extend the shell Git installation helper to run setup with the same Python
  after pip installation, with `LTC_PYTHON` and setup arguments after `--`.
  Add native Windows `scripts/install_from_git.ps1` with `-RepoUrl`, `-Python`,
  optional `-Subdirectory` and `-SetupArguments` for the same pip-then-setup flow.
  Direct pip installs continue to require an explicit setup command. These
  preview changes are on `codex/macos-desktop-callback` and are absent from stable `v0.7.0`.
- Use task record v3 and callback record v2 for new explicit mode intent, with
  backward reads and deliberate rejection by older coordinators.
- Real Mac two-client protocol/cleanup probe passed with an empty profile and
  no model calls. Live Desktop original-session receipt/ACK remains pending.

## 0.7.0 — 2026-09-27

Release the shared task lifecycle and native Linux, macOS and Windows execution
backends as stable. The optional Windows Desktop package-context bridge remains
experimental and retains its documented installation and transport limitations.
PI/DSH adapters and npm/frozen distribution are not included.

### Shared lifecycle and Linux

- Promote the Linux architecture preview: independent systemd task ownership,
  screen compatibility, and non-systemd container deployment.
- Separate platform backends, Agent adapters, private storage, runtime workers and
  callback rendering while preserving legacy screen task records.
- Default new task callbacks to compact envelopes with private detail artifacts;
  retain full-format callbacks and the existing 4/3 reminder policy.
- Add Agent-owned environment/configuration/runtime checks and repair guidance;
  preserve unknown outcomes and inspect durable results before recovery.
- Keep task ownership independent from coordinator hosting, with no automatic
  replay of ambiguous native attempts. Drain and upgrade 0.6 coordinators before
  submitting native task records, or use an isolated queue and Agent profile.

### Windows

- Add an explicit experimental Desktop bridge with native same-user TCP peer
  verification and a private authenticated upstream; two real App Server clients
  can resume the same owned test thread. The explicit package-context route passed Desktop startup, App Tools and
  original-session receipt/ACK on the tested Windows installation.
- Add a Desktop-launched stdio adapter to retain Desktop's injected tool
  environment and Core arguments while sharing that server with LTC.
- Persist Desktop submission intent before sending a turn so parent timeout or
  worker loss cannot cause duplicate delivery; handle WebSocket pong frames.

- Add independent per-attempt Windows Task Scheduler runners and a per-user
  coordinator supervisor, with no automatic business replay or execution limit.
- Add private Windows ACLs, atomic file publication, transferable process-held
  leases, native process/boot identities and runner-owned Job Object containment.
- Support Windows Python virtual environments, recognized npm/batch CLI shims,
  literal PowerShell ACK commands, safe coordinator drain/replacement and removal.
- Cover Windows lifecycle and shared queue contracts with native process tests;
  add Windows installation guidance and Python 3.9/3.12 CI configuration.
- Record the successful native 120-second workload and subsequent original-session
  callback ACK without restarting the workload; default CLI writer contention remains.
- Preserve partial WebSocket frames and fragmented messages across completion-poll
  timeouts on all platforms, including interleaved ping frames.

### macOS

- Add independent one-shot launchd task jobs and a persistent user LaunchAgent
  coordinator, selected automatically on macOS; add `install-launchd --print`.
- Preserve recovery without replay across ambiguous launch outcomes, coordinator
  replacement and reboot; collect exited task registrations after reconciliation.
- Use native macOS host, boot and process identities, identity-bound reload requests
  and UNIX socket peer credentials; support Apple's bundled screen logging.
- Add macOS setup documentation, platform/lifecycle tests and macOS CI coverage.
- Verify a real 120-second original-session Codex callback and durable ACK on macOS;
  add a Windows development handoff with implementation entry points and acceptance criteria.

## 0.7.0a1 — Linux architecture preview

- Add automatic local configuration checks to task commands and `ltc doctor`.
  Failed checks emit an Agent-owned repair/recheck plan with persisted-work state;
  `setup --keep-skill` preserves existing skill customizations during repair.
- Check the observed task/result/callback chain through saved backend identities;
  distinguish missing owners, unknown observations and unresolved handoffs, with
  unsupported-platform short circuits and separate configuration/runtime results.
- Add an independent systemd user-service execution backend, selected per new task;
  retain legacy screen records and an explicit screen fallback.
- Support non-systemd Linux containers with a screen backend and explicit
  standalone/Supervisor hosting; add Docker and AutoDL deployment examples.
- Verify standalone coordinator identity before reloading, including PID namespace
  and process start time; stale PID files cannot authorize signals or prevent startup.
- Separate Agent adapters, Linux/POSIX primitives, atomic storage, runtime worker
  launching and callback rendering for future platform/Agent handoff.
- Default new task-completion callbacks to short envelopes with private full-detail artifacts;
  retain 4/3 reminder cadence, custom handoff instructions and a full-format option.
- Preserve unknown launch outcomes without automatic duplicate execution, and
  validate persisted result identity before completion recovery.
- Document Linux guarantees and future macOS/Windows/PI/DSH extension requirements.
  These future targets are not implemented or advertised as supported.

## 0.6.6 — 2026-09-21

- Add independent standard/user callback reminder intervals, defaulting to 4/3,
  configured with `ltc prompt-policy`. First reminders are always shown.
- Persist per-conversation callback numbers and reminder decisions atomically;
  retries/restarts do not double-count. Keep task data, routing and ACK instructions
  in compact callbacks, and retain full reminders on invalid state/configuration.
- Move always-applicable callback responsibilities into the skill's core rules.

- Use 8-character random hexadecimal IDs for new managed tasks, with atomic
  directory reservation and retry on collision. Existing task IDs remain valid.

## 0.6.5 — 2026-09-14

- Fix Codex child startup on CLI 0.153.4: use explicit automatic-review and
  approval-policy configuration alongside the requested sandbox, instead of the
  mutually exclusive `--approve-for-me` / `--sandbox` combination.
- Promote durable `ltc agent codex|claude` execution from preview to stable.
- Add `--template test`: an independent child authors requirement-based tests and
  a reviewable handoff; the parent executes tests and reports actual outcomes.
- Add user YAML templates in `~/.config/ltc/templates/` and `--template-file`.
  Configure prompts, per-agent model defaults and parent handoff instructions
  without reinstalling. User templates can override built-ins; submission freezes
  the template source and handoff alongside the expanded prompt and configuration.
- Default Codex test authors to `gpt-5.6-luna` with `max` reasoning. Add child-only
  `--model` and Codex `--reasoning-effort` overrides. Claude inherits its own model
  unless overridden; generic agent commands retain existing defaults.
- Persist template version, resolved model/effort, expanded prompt and child argv
  at submission; include profile metadata and execution responsibilities in callbacks.
- Clarify failed/empty/partial authoring handoffs, requirement gaps, and the limits
  of prompt-level role separation in a shared workspace.

Validation uses independent contract tests plus the existing callback/worker suite
and installed-wheel template loading. Generated test quality still requires parent
review; this release does not enforce a tests-only filesystem or execution sandbox.
