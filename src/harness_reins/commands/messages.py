"""reins session, send, reply, inbox and message: sessions on this machine talking to each other."""
from __future__ import annotations

import argparse
import functools
import json
import os
import sys
from pathlib import Path
from typing import Callable, Iterable, Mapping, Optional

from ..core import messages as rules
from ..engine import messages
from ..store import layout, link
from ..store import records as queue_store
from . import callbacks

ARRIVAL_ADVICE = {
    "claude": "Messages reach this open window through the hook `reins setup` installs, under `reins claude`, or "
              "while `reins wait` runs in the background. Without any of them a message waits for the window and "
              "never forks it; once the window closes, it resumes the session headless.",
    "codex": "Messages reach this thread through the Codex queue, and wait there while it is closed.",
    "agy": "Messages reach this open conversation while `reins wait` runs as a background command; start it now "
           "and again after each one. Until then they wait for the window and never race it; once no window has "
           "the conversation open, a message resumes it headless.",
    "dsh": "Messages reach this session while `reins wait` runs as a background job. "
           "Start it now and again after each one; until then they wait in `reins inbox`.",
    "pi": "Messages reach this session through the Reins Pi extension. While it is closed they wait for it to reopen, "
          "or resume it headless if it was opened with `reins pi`.",
}


def _queue(args: argparse.Namespace) -> Path:
    return layout.queue_dir(args).expanduser().absolute()


def _writes_state(command: Callable[[argparse.Namespace], int]) -> Callable[[argparse.Namespace], int]:
    """A sandbox that blocks Reins's directory is common and fixable, so it gets a useful answer."""
    @functools.wraps(command)
    def run(args: argparse.Namespace) -> int:
        try:
            return command(args)
        except OSError as exc:
            print(f"reins: could not use {layout.link_root(_queue(args)).parent} ({exc}). If this session's sandbox blocks "
                  "that directory, approve this command or add the directory to the session's writable roots.",
                  file=sys.stderr)
            return 2
    return run


def _refused(error: rules.Refused) -> int:
    print(f"reins: refused ({error.code}): {error}", file=sys.stderr)
    return 3 if error.alert else 2


def _body(args: argparse.Namespace) -> Optional[str]:
    if args.message_file is not None:
        try:
            if args.message_file == "-":
                return sys.stdin.read()
            return Path(args.message_file).read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise rules.Refused("invalid_record", f"could not read the message: {exc}") from exc
    return args.message


@_writes_state
def session_register(args: argparse.Namespace) -> int:
    try:
        record = messages.register(_queue(args), args, args.name, replace=args.replace)
    except rules.Refused as error:
        return _refused(error)
    print(f"{record['name']} now names this {record['harness']} session.")
    print(ARRIVAL_ADVICE[str(record["harness"])])
    return 0


def session_list(args: argparse.Namespace) -> int:
    queue = _queue(args)
    rows = [{"name": record["name"], "harness": record["harness"], "arrival": messages.arrival(record),
             "cwd": record.get("cwd"), "session": record.get("session"), "registered_at": record.get("registered_at")}
            for record in link.sessions(queue)]
    for bridge in link.bridges(queue):
        if bridge.get("chat") is not None:
            rows.append({"name": f"{bridge.get('as')}@{bridge.get('name')}", "harness": "telegram", "arrival": "bridge",
                         "cwd": None, "session": None, "registered_at": None})
    for peer in link.peers(queue):
        if peer.get("state") == "active":
            alias = str(peer["alias"])
            rows += [{"name": f"{item['name']}@{alias}", "harness": item["harness"], "arrival": "other-machine",
                      "cwd": None, "session": None, "registered_at": None} for item in link.load_names(queue, alias)]
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    if not rows:
        print("No named sessions. Inside a session, run: reins session register NAME")
        return 0
    for row in rows:
        print(f"{row['name']:<20} {row['harness']:<7} {row['arrival']:<13} {row['cwd'] or ''}".rstrip())
    print("arrival: live = reaches it now; codex-queue = Codex delivers it; window = waits for this open window's next `reins wait` or for it to close; resume = a headless resume delivers it; inbox = waits until it is read; other-machine = a paired machine delivers it (reins link list)")
    return 0


@_writes_state
def session_start(args: argparse.Namespace) -> int:
    from ..harness import AGENTS
    from .tui import launch
    from .tui.live import LiveBackend, Zellij

    task = args.task or ""
    if args.task_file is not None:
        try:
            task = sys.stdin.read() if args.task_file == "-" else Path(args.task_file).read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            print(f"reins session start: could not read the task: {exc}", file=sys.stderr)
            return 2
    # Nothing of the session this runs in passes on: the new one is its own, and the partner's notice comes
    # from Reins, not from whoever ran this.
    environment = AGENTS.child_environment(os.environ)
    zellij = None
    if args.agent != "claude":
        executable = launch.zellij_executable(environment)
        directory = launch.config_dir()
        if executable is not None and launch.session_state(executable, directory) == "running":
            zellij = Zellij(executable, session=launch.SESSION_NAME, config_dir=str(directory),
                            environment=environment)
    queue = _queue(args)
    # A named session that starts one coordinates it. Inside an agent session that is the only coordinator it
    # can give: naming another would assign a team, which only the user does.
    try:
        current = messages.current_session(argparse.Namespace(agent=None, session=None))
    except rules.Refused:
        current = None
    inside = launch.inside_agent(os.environ) is not None
    caller = messages.name_of(queue, *current) if current else None
    if inside and args.partner is not None and args.partner != caller:
        print("reins session start: --with names another coordinator, and only your user assigns those; from a "
              "session, the new one's coordinator is that session", file=sys.stderr)
        return 2
    coordinator = args.partner if args.partner is not None else caller  # None: a session on its own task
    backend = LiveBackend(queue_root=queue, environment=environment, zellij=zellij)
    result = backend.start_named(args.name, args.agent, args.cwd or os.getcwd(), task.strip(), coordinator)
    print(f"reins session start: {result.message}", file=sys.stdout if result.ok else sys.stderr)
    if result.ok and coordinator is None and current:
        print(f"reins session start: this session has no name, so @{args.name} works on its own and reports to "
              "nobody; to lead it as a team, run `reins session register NAME` here before starting others")
    return 0 if result.ok else 2


def _not_an_agent(command: str) -> Optional[int]:
    """`reins team` changes are the user's: refuse them inside an agent session, as `reins tui` refuses to run."""
    from .tui import launch
    agent = launch.inside_agent(os.environ)
    if agent is None:
        return None
    print(f"reins team {command}: refused: this runs inside a {agent} session, and only your user assigns teams. "
          "Ask your user to run it in a terminal, from the Reins screen, or in their paired chat.", file=sys.stderr)
    return 2


@_writes_state
def team_assign(args: argparse.Namespace) -> int:
    from ..engine import team
    refused = _not_an_agent("assign")
    if refused is not None:
        return refused
    try:
        print(team.assign(_queue(args), args.name, args.to))
    except rules.Refused as error:
        return _refused(error)
    return 0


@_writes_state
def team_release(args: argparse.Namespace) -> int:
    from ..engine import team
    refused = _not_an_agent("release")
    if refused is not None:
        return refused
    try:
        print(team.release(_queue(args), args.name))
    except rules.Refused as error:
        return _refused(error)
    return 0


def team_show(args: argparse.Namespace) -> int:
    from ..engine import team
    print(team.describe(_queue(args)))
    return 0


@_writes_state
def session_unregister(args: argparse.Namespace) -> int:
    try:
        found = messages.unregister(_queue(args), args.name)
    except rules.Refused as error:
        return _refused(error)
    if not found:
        print(f"reins: no session is named {args.name}", file=sys.stderr)
        return 2
    print(f"{args.name} no longer names a session. Messages already sent to it stay with that session.")
    return 0


def _report(queue: Path, message: Mapping[str, object], as_json: bool) -> None:
    item = messages.summary(queue, message)
    if as_json:
        print(json.dumps(item, ensure_ascii=False, indent=2))
        return
    print(f"{item['id']} queued for {item['to']} (thread {item['thread']}, hop {item['hop']})")
    if item.get("note"):
        print(f"Note: {item['note']}.")


@_writes_state
def send(args: argparse.Namespace) -> int:
    queue = _queue(args)
    try:
        body = _body(args)
        attach = getattr(args, "attach", None) or []
        if not body and not args.subject and not attach:
            raise rules.Refused("invalid_record", "nothing to send: pass --message, --message-file, --subject or --attach")
        names = args.name if isinstance(args.name, list) else [args.name]
        sent = messages.send_many(queue, args, names, subject=args.subject, body=body or "",
                                  refs=[rules.parse_ref(ref) for ref in args.ref or []], wake=args.wake,
                                  attachments=attach)
    except rules.Refused as error:
        return _refused(error)
    if args.json and len(sent) > 1:
        print(json.dumps([messages.summary(queue, message) for message in sent], ensure_ascii=False, indent=2))
        _warn_unreachable(queue, sent)
        _warn_asking(queue, sent)
        _warn_unattended(queue, sent)
        return 0
    for message in sent:
        _report(queue, message, args.json)
    _warn_unreachable(queue, sent)
    _warn_asking(queue, sent)
    _warn_unattended(queue, sent)
    return 0


def _warn_asking(queue: Path, sent: Iterable[Mapping[str, object]]) -> None:
    """Say when a session here cannot take the message yet because a choice dialog holds its window."""
    from ..engine import asking
    for name in dict.fromkeys(str(item["to"]["name"]) for item in sent
                              if not isinstance(item.get("sent"), dict) and isinstance(item.get("to"), dict)):
        text = asking.note(queue, name)
        if text:
            print(f"Note: {text}.", file=sys.stderr)


def _warn_unattended(queue: Path, sent: Iterable[Mapping[str, object]]) -> None:
    """Say when an agy session here has its window open but nothing in it listening, so the message just waits.

    An agy turn that ends on an error (a used-up quota, say) can leave its window without its background
    `reins wait`, and the daemon never resumes a session beside its open window.
    """
    from ..engine import delivery

    for name in dict.fromkeys(str(item["to"]["name"]) for item in sent
                              if not isinstance(item.get("sent"), dict) and isinstance(item.get("to"), dict)):
        record = link.load_session(queue, name)
        # Only agy: a Claude Code window's Reins hook is not counted as listening during a turn, yet delivers at
        # its end, so the same reading would be wrong there.
        if not record or record.get("harness") != "agy":
            continue
        if messages.arrival(record) != "window":
            continue
        # A headless run holds agy's presence lock too; the message follows once it ends, so that is no window.
        if not delivery.target_lock_is_held({"agent": "agy",
                                             "target": {"kind": "session", "session": str(record.get("session"))}}):
            print(f"Note: {name} has its window open, but no `reins wait` is running in it, so this message waits "
                  "until one starts there or the window closes. If the answer matters, tell your user.",
                  file=sys.stderr)


def _warn_unreachable(queue: Path, sent: Iterable[Mapping[str, object]]) -> None:
    """Say at once when a paired machine cannot be reached now, and why, so nobody has to dig for it."""
    from ..engine import link_sync
    for alias in dict.fromkeys(str(item["sent"].get("peer") or item["sent"].get("bridge"))
                               for item in sent if isinstance(item.get("sent"), dict)):
        problem = link_sync.problem(queue, alias)
        if problem:
            print(f"Note: {alias} cannot be reached right now: {problem}. The message waits in the outbox and goes "
                  f"by itself once {alias} is back; `reins link list` shows the details.", file=sys.stderr)


@_writes_state
def reply(args: argparse.Namespace) -> int:
    queue = _queue(args)
    try:
        body = _body(args)
        attach = getattr(args, "attach", None) or []
        if not body and not args.subject and not attach:
            raise rules.Refused("invalid_record", "nothing to send: pass --message, --message-file, --subject or --attach")
        parent = messages.resolve(queue, args.id)
        message = messages.reply(queue, args, str(parent["id"]), subject=args.subject, body=body or "",
                                 refs=[rules.parse_ref(ref) for ref in args.ref or []], wake=args.wake,
                                 attachments=attach)
    except rules.Refused as error:
        return _refused(error)
    _report(queue, message, args.json)
    _warn_unreachable(queue, [message])
    # Replying proves the message was read, so the reply is also its ACK.
    callbacks.ack(argparse.Namespace(id=parent["local"]["callback"], callback_id=None, message="replied",
                                     queue_dir=str(queue)))
    return 0


def _print_rows(rows: Iterable[Mapping[str, object]], *, sent: bool) -> None:
    for row in rows:
        party = f"to {row['to']}" if sent else f"from {row['from']}"
        print(f"{row['id']}  {row['state']:<9} {row['created_at']}  {party}: {row['subject']}")


def inbox(args: argparse.Namespace) -> int:
    queue = _queue(args)
    try:
        name = args.name
        if args.thread and not rules.is_thread_id(args.thread):
            raise rules.Refused("invalid_record", f"{args.thread!r} is not a thread id")
        if name is None and not args.thread:
            current = messages.current_session(args)
            name = messages.name_of(queue, *current) if current else None
            if name is None:
                raise rules.Refused("unknown_name", "whose inbox? Run this in a named session, or pass --name NAME or --thread ID")
        elif name is not None:
            rules.validate_name(name)
    except rules.Refused as error:
        return _refused(error)
    rows = []
    for message in [*link.all_messages(queue), *(link.all_sent(queue) if args.sent or args.thread else [])]:
        if args.thread:
            selected = message.get("thread") == args.thread
        elif args.sent:
            selected = message["from"].get("name") == name and not message.get("local", {}).get("peer")
        else:
            selected = message["to"]["name"] == name
        if selected:
            rows.append(messages.summary(queue, message))
    rows.sort(key=lambda row: str(row["created_at"]))
    if not args.all and not args.thread and not args.sent:
        rows = [row for row in rows if row["state"] in messages.UNREAD_STATES]
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    if not rows:
        print("No messages." if args.all or args.thread or args.sent else "No unread messages.")
        return 0
    _print_rows(rows, sent=args.sent)
    if not args.sent and not args.thread:
        print("Read one: reins message show ID")
    return 0


def message_show(args: argparse.Namespace) -> int:
    queue = _queue(args)
    try:
        message = messages.resolve(queue, args.id)
    except rules.Refused as error:
        return _refused(error)
    item = messages.summary(queue, message)
    if args.json:
        print(json.dumps(dict(item, body=message.get("body"), refs=message.get("refs")), ensure_ascii=False, indent=2))
        return 0
    print(f"State: {item['state']}")
    if item.get("note"):
        print(f"Note from Reins: {item['note']}.")
    print(rules.body_text(message))
    if item["state"] in messages.UNREAD_STATES and item.get("callback"):
        print(f"\nACK after reading: reins ack {item['callback']}")
    return 0


def readmsg(args: argparse.Namespace) -> int:
    """`reins readmsg ID`: a message's text, read-only, so a harness can allow it once (no file outside the
    project to open, no shell to improvise)."""
    try:
        text = messages.read_text(_queue(args), args.id)
    except rules.Refused as error:
        return _refused(error)
    sys.stdout.write(text if text.endswith("\n") else text + "\n")
    return 0


@_writes_state
def message_alerts(args: argparse.Namespace) -> int:
    queue = _queue(args)
    guard = None
    if args.clear:
        queue_store.ensure_daemon_dirs(queue)
        guard = link.lock(queue)
    try:
        if args.clear:
            print(f"Cleared {link.clear_alerts(queue)} alert(s). Threads stay stopped; a new message starts a new thread.")
            return 0
    finally:
        if guard is not None:
            queue_store.release_owner_lock(guard, remove=False)
    found = link.alerts(queue)
    if not found:
        print("No message threads have stopped at a limit.")
        return 0
    for alert in found:
        print(f"{alert.get('at')}  {alert.get('from')} to {alert.get('to')}: {alert.get('reason')}")
    print("Clear these with: reins message alerts --clear")
    return 0
