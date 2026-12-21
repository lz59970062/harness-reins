"""Sessions talking to sessions on one machine: names, admission, limits and what became of a message.

A message becomes one ordinary callback, so delivery, target locks, ACK and
``reins retry`` are the ones every result already uses. Only the route differs,
and ``wake`` decides it: ``never`` may not start a process, ``resume`` may, and
a session a job result would resume (Claude Code, managed Pi) defaults to ``resume``. Limits
are checked at admission and any refusal stops there, with an alert for a person
rather than a reply that could become the next turn of the same conversation.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
from pathlib import Path
import sys
import time
from typing import Mapping, Optional, Sequence

from ..core import capabilities, envelope, ids, linkwire, messages as rules, records, results, targets
from ..harness import get_agent
from ..harness.base import (DEFAULT_APPROVALS_REVIEWER, DEFAULT_APPROVAL_POLICY, DEFAULT_CLAUDE_PERMISSION_MODE,
                            DEFAULT_SANDBOX_MODE)
from ..harness.agy import server as agy_server
from ..harness.agy import session as agy_session
from ..harness.claude import session as claude_session
from ..harness.claude.adapter import CLAUDE_PERMISSION_MODE_ENV
from ..harness.pi import channel as pi_channel
from ..store import layout, link
from ..store import records as queue_store
from . import dispatch, goals, joining, native_queue, peering, recovery, resume_environment, rooms, routes, team
from . import tasks as managed_tasks

EXPIRED_NOTE = "message expired before it was read"
MAINTAIN_INTERVAL = 30.0
UNREAD_STATES = ("queued", "published", "failed", "unknown")
_last_maintained = 0.0
REPORT_INTERVAL = 3.0
LINK_GRACE = 60.0  # seconds a pairing may fail to send before its messages go through a shared room (section 13.4)
_last_reported = 0.0


def current_session(args: argparse.Namespace) -> Optional[tuple[str, str]]:
    """(harness, session) this command runs in, or None from a plain shell. Never inferred from anything else."""
    agent = dispatch.resolve_agent(args)
    session = getattr(args, "session", None) or os.environ.get(get_agent(agent).session_id_env, "").strip()
    if not session:
        return None
    try:
        return agent, pi_channel.canonical_session(session) if agent == "pi" else session
    except ValueError as exc:
        raise rules.Refused("invalid_record", str(exc)) from exc


def name_of(queue: Path, harness: str, session: str) -> Optional[str]:
    for record in link.sessions(queue):
        if record.get("harness") == harness and record.get("session") == session:
            return str(record["name"])
    return None


ACTIVE_TASK_STATES = ("submitted", "launching", "running")


def expects_callbacks(queue: Path, harness: str, session: str) -> bool:
    """Whether something may still call back into this session: a task it started, an active goal and its
    inactivity reminders, or a name messages reach."""
    if name_of(queue, harness, session) is not None:
        return True
    return (goals.has_active_goal(queue, harness, session)
            or any(task.get("state") in ACTIVE_TASK_STATES for task in managed_tasks.session_tasks(queue, harness, session)))


def _route(harness: str) -> dict[str, object]:
    """Everything delivery needs that only the receiving session's own environment knows."""
    route: dict[str, object] = {}
    if harness == "codex":
        route.update(native_queue.route_fields())
    elif harness == "pi":
        route.update(pi_channel.route_fields())
    route.update(approvals_reviewer=os.environ.get("REINS_APPROVALS_REVIEWER", DEFAULT_APPROVALS_REVIEWER),
                 approval_policy=os.environ.get("REINS_APPROVAL_POLICY", DEFAULT_APPROVAL_POLICY),
                 sandbox_mode=os.environ.get("REINS_SANDBOX_MODE", DEFAULT_SANDBOX_MODE),
                 permission_mode=os.environ.get(CLAUDE_PERMISSION_MODE_ENV, DEFAULT_CLAUDE_PERMISSION_MODE))
    return route


def _coordinating(queue: Path, name: str, doing: str) -> None:
    """Refuse to let ``name`` go while sessions here take it as their coordinator (engine/team.py)."""
    found = team.members(queue, name)
    if found:
        raise rules.Refused("name_taken", f"@{name} coordinates {', '.join('@' + item for item in found)}, which "
                                          f"trust messages from that name, so it cannot be {doing}. Release or "
                                          f"reassign them first: reins team release NAME, or reins team assign NAME "
                                          "--to OTHER")


def register(queue: Path, args: argparse.Namespace, name: str, *, replace: bool) -> dict[str, object]:
    rules.validate_name(name)
    current = current_session(args)
    if current is None:
        agent = dispatch.resolve_agent(args)
        raise rules.Refused("invalid_record", f"cannot tell which session to name: {get_agent(agent).session_id_env} is "
                                              "unset. Run this inside the session, or pass --agent and --session.")
    harness, session = current
    route = _route(harness)
    if harness == "codex":
        capability = native_queue.inspect_route({"agent": "codex", "target": targets.session(session),
                                                 "callback_mode": "codex-queue", **route}, timeout=10)
        if capability["status"] == "blocked":
            raise rules.Refused("unsupported_capability", f"this Codex cannot receive messages: {capability.get('action')}")
    queue_store.ensure_daemon_dirs(queue)
    guard = link.lock(queue)
    try:
        holder = link.load_session(queue, name)
        taken = holder is not None and (holder.get("harness"), holder.get("session")) != (harness, session)
        if taken and not replace:
            raise rules.Refused("name_taken", f"{name} already names another {holder.get('harness')} session. "
                                              "Choose another name, or pass --replace to take it over.")
        if taken:
            _coordinating(queue, name, "taken over by another session")
        previous = name_of(queue, harness, session)
        # A rename or a second register keeps the session's coordinator: only the user changes that.
        kept = team.coordinator(link.load_session(queue, previous) if previous else None)
        if previous not in (None, name):
            if not replace:
                raise rules.Refused("name_taken", f"this session is already named {previous}. Pass --replace to rename it.")
            _coordinating(queue, previous, "renamed")
            link.remove_session(queue, previous)
        record = {"schema": rules.SESSION_SCHEMA, "name": name, "harness": harness, "session": session,
                  "cwd": os.path.abspath(getattr(args, "cwd", None) or os.getcwd()),
                  "registered_at": results.timestamp(time.time()), "route": route}
        if kept is not None:
            record["coordinator"] = kept
        link.save_session(queue, record)
        link.save_session_environment(queue, name, resume_environment.session_environment(os.environ))
        _expect_waiter(args)
        return record
    finally:
        queue_store.release_owner_lock(guard, remove=False)


def unregister(queue: Path, name: str) -> bool:
    guard = link.lock(queue)
    try:
        found = link.load_session(queue, name) is not None
        if found:
            _coordinating(queue, name, "unregistered")
        link.remove_session(queue, name)
        return found
    finally:
        queue_store.release_owner_lock(guard, remove=False)


def arrival(record: Mapping[str, object]) -> str:
    """How a message reaches this session right now. A hint at reading time, never a basis for delivery."""
    harness, session = record.get("harness"), str(record.get("session"))
    probe = {"agent": harness, "target": targets.session(session), **dict(record.get("route") or {})}
    if harness == "codex":
        return "codex-queue"
    if harness == "agy":
        if agy_server.conversation_hosted_by_server(session, os.environ):
            return "live"
        return "window" if agy_session.window_open(session, os.environ) else "resume"
    if claude_session.live_wait_agent(harness) is not None:
        if claude_session.live_watcher_is_held(probe):
            return "live"
        if _live_only(str(harness)):
            return "inbox"
        return "window" if claude_session.open_window(session, os.environ) is not None else "resume"
    return "live" if pi_channel.live_mailbox_open(probe) else "resume" if _managed_pi(record) else "inbox"


def _stop(queue: Path, key: str, message: Mapping[str, object], text: str) -> rules.Refused:
    link.save_alert(queue, key, {"at": results.timestamp(time.time()), "reason": text, "thread": message["thread"],
                                 "from": rules.sender_text(message), "to": message["to"]["name"]})
    return rules.Refused("limit_exceeded", f"{text}. Stop messaging about this and tell your user; "
                                           "a person has been alerted.", alert=True)


def _admit_limits(queue: Path, message: Mapping[str, object], thread: dict[str, object],
                  rates: dict[str, list[float]], limits: Mapping[str, float], now: float, *,
                  waits_here: bool = True) -> None:
    """Refuse a message past a limit. ``waits_here``: it becomes a pending callback on this machine, which a
    message for another machine does not (that one only goes to the outbox)."""
    thread_key = str(message["thread"])
    sender = str(message["from"]["name"] or rules.SHELL_SENDER)
    pair = f"{sender}>{message['to']['name']}"
    if message["hop"] > limits["hop"]:
        raise _stop(queue, thread_key, message, f"thread {thread_key} reached the limit of {limits['hop']:g} replies in a row")
    if thread["count"] >= limits["thread_messages"]:
        raise _stop(queue, thread_key, message, f"thread {thread_key} reached the limit of {limits['thread_messages']:g} messages")
    if sum(1 for at in thread["recent"] if now - at < 60) >= limits["thread_per_minute"]:
        raise _stop(queue, thread_key, message, f"thread {thread_key} reached the limit of {limits['thread_per_minute']:g} messages a minute")
    if sum(1 for at in rates.get(sender, []) if now - at < 60) >= limits["sender_per_minute"]:
        raise _stop(queue, sender, message, f"{sender} reached the limit of {limits['sender_per_minute']:g} messages a minute")
    if sum(1 for at in rates.get(pair, []) if now - at < 3600) >= limits["pair_per_hour"]:
        raise _stop(queue, pair, message, f"{sender} reached the limit of {limits['pair_per_hour']:g} messages an hour "
                                          f"to {message['to']['name']}")
    if waits_here and sum(1 for _ in (queue / "pending").glob("m-*.json")) >= limits["pending_messages"]:
        raise _stop(queue, "pending", message, f"{limits['pending_messages']:g} messages are already waiting on this machine")


def _sender(queue: Path, args: argparse.Namespace) -> tuple[Optional[str], Optional[str]]:
    """(name, harness); a session must have a name so that a reply can reach it. A notice comes from Reins."""
    if getattr(args, "reins_notice", False):
        return None, None
    current = current_session(args)
    if current is None:
        return None, None
    name = name_of(queue, *current)
    if name is None:
        raise rules.Refused("unknown_name", "this session has no name, so nobody could reply to it. "
                                            "Run: reins session register NAME")
    return name, current[0]


def send(queue: Path, args: argparse.Namespace, to: str, *, subject: Optional[str], body: str, refs: list[dict[str, str]],
         wake: Optional[str] = None, reply_to: Optional[str] = None, held: bool = False,
         attachments: Sequence[str] = ()) -> dict[str, object]:
    """Admit one message and queue its callback, or raise Refused with nothing queued.

    ``held``: the caller already holds the link lock (send_many does, for all its recipients).
    ``attachments``: files to send with it, which only a bridge to a chat app carries.
    """
    name, alias = linkwire.parse_address(to)
    if alias is not None and link.load_bridge(queue, alias) is not None:
        return _send_bridge(queue, args, name, alias, subject=subject, body=body, reply_to=reply_to, held=held,
                            attachments=attachments)
    if attachments:
        raise rules.Refused("invalid_record", f"--attach reaches only a chat app bridge (NAME@BRIDGE), not {to}; "
                                              "between sessions, pass a file with --ref path:PATH. Nothing was sent.")
    if alias is not None:
        parent_node = None
        if reply_to is not None:
            parent = link.load_message(queue, reply_to)
            if parent is not None and parent["local"].get("peer"):
                candidate = (parent.get("from") or {}).get("node")
                if isinstance(candidate, str) and candidate and alias in (parent["local"].get("peer"), candidate):
                    parent_node = candidate
        peer = link.peer_by_node(queue, parent_node) if parent_node is not None else link.load_peer(queue, alias)
        if peer is None and parent_node is None and linkwire.is_node_id(alias):
            peer = link.peer_by_node(queue, alias)
        active = peer is not None and peer.get("state") == "active"
        peer_alias = str(peer["alias"]) if active else alias
        target_node = parent_node or (str(peer["node"]) if active else None)
        route = (_room_route(queue, alias, target_node)
                 if not active or _link_down(queue, peer_alias, time.time()) else None)
        return _send_remote(queue, args, name, peer_alias if active else alias, subject=subject, body=body, refs=refs,
                            wake=wake, reply_to=reply_to, held=held, route=route)
    rules.validate_address(to)
    rules.validate_body(body)
    queue_store.ensure_daemon_dirs(queue)
    guard = None if held else link.lock(queue)
    try:
        sender_name, sender_harness = _sender(queue, args)
        remind = _expecting(args, sender_name)
        target = link.load_session(queue, to)
        if target is None:
            known = ", ".join(sorted(str(item["name"]) for item in link.sessions(queue))) or "none registered"
            raise rules.Refused("unknown_name", f"no session is named {to}; nothing was sent. Names: {known}.")
        parent = None
        if reply_to is not None:
            parent = link.load_message(queue, reply_to)
            if parent is None or parent["local"].get("peer"):
                raise rules.Refused("unknown_name", f"no message {reply_to} on this machine")
        wake = wake or _default_wake(target)
        limits = link.limits(queue)
        now = time.time()
        message = rules.new_message(
            node=link.node_id(queue), sender_name=sender_name, sender_harness=sender_harness, to=to,
            subject=subject if subject is not None else rules.subject_from(body, sender_name or rules.SHELL_SENDER),
            body=body, refs=refs, wake=wake, thread=parent["thread"] if parent else None,
            in_reply_to=parent["id"] if parent else None, hop=int(parent["hop"]) + 1 if parent else 0,
            ttl_days=limits["ttl_days"], now=now)
        while link.message_path(queue, str(message["id"])).exists():  # the same millisecond and random part
            message["id"] = rules.new_message_id(now)
        _admit(queue, message, target, wake=wake, sender=str(sender_name or rules.SHELL_SENDER), limits=limits, now=now,
               local={"remind": dict(remind, since=now, at=now + remind["after"])} if remind else None)
        _expect_waiter(args)
        return message
    finally:
        queue_store.release_owner_lock(guard, remove=False)  # None when the caller holds it


def _effective_wake(target: Mapping[str, object], wake: str) -> tuple[str, Optional[str]]:
    """What the receiving session's harness allows of ``wake``, and a note for the reader when that is less."""
    harness = str(target["harness"])
    if wake == "resume" and _live_only(harness):
        return "never", f"{get_agent(harness).display_name} cannot be resumed headless, so a closed session is not started"
    if wake == "resume" and harness == "pi" and not _managed_pi(target):
        return "never", "only a session opened with `reins pi` can be resumed headless, so a closed one gets this when it reopens"
    return wake, None


def _admit(queue: Path, message: dict[str, object], target: Mapping[str, object], *, wake: str, sender: str,
           limits: Mapping[str, float], now: float, note: Optional[str] = None,
           local: Optional[Mapping[str, object]] = None) -> None:
    """The one admission every message goes through, local or from a paired machine; under the link lock.

    ``sender`` is the key the limits count: a session name here, ``@machine`` for another machine.
    """
    name = str(target["name"])
    thread = link.load_thread(queue, str(message["thread"]))
    rates = link.load_rates(queue)
    _admit_limits(queue, dict(message, **{"from": dict(message["from"], name=sender)}), thread, rates, limits, now)
    effective, harness_note = _effective_wake(target, wake)
    message["local"] = {"name": name, "harness": target["harness"], "session": target["session"],
                        "cwd": target["cwd"], "route": target.get("route") or {}, "wake": effective,
                        "note": note or harness_note, "callback": ids.callback_id(str(message["id"])),
                        "admitted_at": now, **(local or {})}
    # Marked here, on the receiving machine, from its own record: only the receiver's direct coordinator counts.
    if _from_coordinator(target, message):
        message["local"]["coordinator"] = team.coordinator(target)
    # Counted first: a crash below then errs towards the limit, never past it.
    _count(queue, thread, rates, sender, name, now)
    # The record before the callback: if this process dies now, maintain() queues the callback it names.
    link.save_message(queue, message)
    _queue_callback(queue, message, link.load_session_environment(queue, name))


def _from_coordinator(target: Mapping[str, object], message: Mapping[str, object]) -> bool:
    """Whether ``message`` comes from the session ``target``'s record names as its coordinator."""
    wanted = team.coordinator(target)
    sender = message["from"].get("name")
    local = message.get("local") or {}
    if wanted is None or not isinstance(sender, str) or local.get("bridge"):
        return False
    return (f"{sender}@{local['peer']}" if local.get("peer") else sender) == wanted


def send_many(queue: Path, args: argparse.Namespace, names: list[str], *, subject: Optional[str], body: str,
              refs: list[dict[str, str]], wake: Optional[str] = None,
              attachments: Sequence[str] = ()) -> list[dict[str, object]]:
    """One message to each of ``names``, or to none of them.

    Each recipient gets an ordinary message of its own (own thread, own receipts), so every rule of a single
    send applies to each, counted once per recipient. Everything this machine can check is checked for all
    of them first; a name on another machine is checked there, as for a single send.
    """
    recipients = list(dict.fromkeys(names))  # the same name twice gets one message
    if len(recipients) == 1:
        return [send(queue, args, recipients[0], subject=subject, body=body, refs=refs, wake=wake,
                     attachments=attachments)]
    rules.validate_body(body)
    queue_store.ensure_daemon_dirs(queue)
    guard = link.lock(queue)
    try:
        sender_name, _ = _sender(queue, args)
        sender = str(sender_name or rules.SHELL_SENDER)
        limits = link.limits(queue)
        now = time.time()
        rates = {key: list(times) for key, times in link.load_rates(queue).items()}  # a copy to count into
        pending = sum(1 for _ in (queue / "pending").glob("m-*.json"))
        for to in recipients:
            name, alias = linkwire.parse_address(to)
            if alias is not None and link.load_bridge(queue, alias) is not None:
                _paired_bridge(queue, name, alias)
            elif attachments:
                raise rules.Refused("invalid_record", f"--attach reaches only a chat app bridge, not {to}; "
                                                      "nothing was sent to anyone.")
            elif alias is not None:
                peer = link.load_peer(queue, alias) or (
                    link.peer_by_node(queue, alias) if linkwire.is_node_id(alias) else None)
                active = peer is not None and peer.get("state") == "active"
                if not active and _room_route(queue, alias, None) is None:
                    _active_peer(queue, alias)
            elif link.load_session(queue, name) is None:
                raise rules.Refused("unknown_name", f"no session is named {name}; nothing was sent to anyone.")
            elif pending >= limits["pending_messages"]:
                raise _stop(queue, "pending", {"thread": None, "from": {"name": sender}, "to": {"name": to}},
                            f"{limits['pending_messages']:g} messages are already waiting on this machine. "
                            "Nothing was sent to anyone")
            else:
                pending += 1  # a local message waits as a callback here
            probe = {"thread": rules.new_thread_id(), "hop": 0, "from": {"name": sender, "harness": None},
                     "to": {"name": to}}
            try:
                # The pending count is checked above, counting the local recipients before this one.
                _admit_limits(queue, probe, {"count": 0, "recent": []}, rates, limits, now, waits_here=False)
            except rules.Refused as exc:
                raise rules.Refused(exc.code, f"{exc} Nothing was sent to anyone.", alert=exc.alert) from None
            rates[sender] = rates.get(sender, []) + [now]
            rates[f"{sender}>{to}"] = rates.get(f"{sender}>{to}", []) + [now]
        return [send(queue, args, to, subject=subject, body=body, refs=refs, wake=wake, held=True,
                     attachments=attachments)
                for to in recipients]
    finally:
        queue_store.release_owner_lock(guard, remove=False)


def _count(queue: Path, thread: dict[str, object], rates: dict[str, list[float]], sender: str, to: str,
           now: float) -> None:
    """Record one admitted message against its sender, the pair and its thread; under the link lock.

    The rates go first: they are what stops a peer, and a thread's own count only ever errs high on a retry.
    """
    rates[sender] = [at for at in rates.get(sender, []) if now - at < 60] + [now]
    pair = f"{sender}>{to}"
    rates[pair] = [at for at in rates.get(pair, []) if now - at < 3600] + [now]
    link.save_rates(queue, rates)
    thread["count"] = int(thread["count"]) + 1
    thread["recent"] = [at for at in thread["recent"] if now - at < 60] + [now]
    thread["last_at"] = now
    link.save_thread(queue, thread)


# Other machines ----------------------------------------------------------------------
# A message to name@machine goes to sent/ and the outbox; _link-sync carries it. What arrives from a
# paired machine lands in inbound/ and is admitted here, by the same rules and limits as `reins send`.

def _active_peer(queue: Path, alias: str) -> dict[str, object]:
    peer = link.load_peer(queue, alias)
    if peer is None or peer.get("state") != "active":
        known = ", ".join(sorted(str(item["alias"]) for item in link.peers(queue) if item.get("state") == "active"))
        raise rules.Refused("unknown_peer", f"no machine is paired as {alias}, and none by that name was met in a "
                                            f"Telegram group; nothing was sent. Paired: {known or 'none'}. Pair one "
                                            "with reins link connect HOST, or add both machines' bots to one group")
    return peer


def _link_down(queue: Path, alias: str, now: float) -> bool:
    """Whether the pairing with ``alias`` has failed to send for longer than LINK_GRACE."""
    since = results.seconds(link.load_status(queue, alias).get("send_since"))
    return since is not None and now - since >= LINK_GRACE


def _room_route(queue: Path, alias: str, node: Optional[str]) -> Optional[dict[str, object]]:
    """A shared room where this machine met a bot of ``node`` (or, with no pairing, ``alias``):
    {bridge, room, bot, node}. None when there is none; refuses with ``ambiguous_peer`` if several
    distinct nodes share ``alias``."""
    return rooms.resolve_machine(queue, alias, node=node)


def _relay_wire(record: Mapping[str, object], alias: str, route: Mapping[str, object],
                parent: Optional[Mapping[str, object]] = None, *, own_name: Optional[str] = None) -> str:
    """What _bridge-sync posts in the room for a message to ``alias``; a reply answers its parent's room message."""
    message = {key: value for key, value in record.items() if key != "sent"}
    local = (parent or {}).get("local") or {}
    same_room = local.get("room") == route["room"] and local.get("room_message_id") is not None
    return json.dumps({"id": record["id"], "kind": "relay", "room": route["room"], "to_bot": route["bot"],
                       "topic": local.get("topic") if same_room else None,
                       "reply_to": local.get("room_message_id") if same_room else None,
                       "sender": f"{message['from'].get('name') or rules.SHELL_SENDER}@{own_name or linkwire.own_alias()}",
                       "recipient": f"{message['to']['name']}@{alias}", "message": message}, ensure_ascii=False)


def _send_remote(queue: Path, args: argparse.Namespace, name: str, alias: str, *, subject: Optional[str], body: str,
                 refs: list[dict[str, str]], wake: Optional[str], reply_to: Optional[str],
                 held: bool = False, route: Optional[Mapping[str, object]] = None) -> dict[str, object]:
    """To a session on another machine: through the pairing, or, with ``route``, through a shared room."""
    rules.validate_body(body)
    queue_store.ensure_daemon_dirs(queue)
    guard = None if held else link.lock(queue)
    try:
        peer = _active_peer(queue, alias) if route is None else {"node": route["node"]}
        sender_name, sender_harness = _sender(queue, args)
        remind = _expecting(args, sender_name)
        parent = None
        if reply_to is not None:
            parent = link.load_message(queue, reply_to)
            if (parent is None or not parent["local"].get("peer")
                    or (parent.get("from") or {}).get("node") != peer["node"]):
                raise rules.Refused("unknown_name", f"no message {reply_to} from {alias} on this machine")
        limits = link.limits(queue)
        now = time.time()
        node = link.node_id(queue)
        message = rules.new_message(
            node=node, sender_name=sender_name, sender_harness=sender_harness, to=name,
            subject=subject if subject is not None else rules.subject_from(body, sender_name or rules.SHELL_SENDER),
            body=body, refs=refs, wake=wake or "never", thread=parent["thread"] if parent else None,
            in_reply_to=str(parent["origin_id"]) if parent else None, hop=int(parent["hop"]) + 1 if parent else 0,
            ttl_days=limits["ttl_days"], now=now)
        message["to"]["node"] = peer["node"]
        message["wake_asked"] = wake is not None  # otherwise the receiver uses its own default
        while link.sent_path(queue, str(message["id"])).exists() or link.message_path(queue, str(message["id"])).exists():
            message["id"] = rules.new_message_id(now)
        label = f"{name}@{alias}"
        thread = link.load_thread(queue, str(message["thread"]))
        rates = link.load_rates(queue)
        sender = str(sender_name or rules.SHELL_SENDER)
        _admit_limits(queue, dict(message, to=dict(message["to"], name=label)), thread, rates, limits, now,
                      waits_here=False)
        _count(queue, thread, rates, sender, label, now)
        # The record holds its file until the outbox has it, so a crash between the two writes is repaired by
        # maintain(); writing the outbox file twice is harmless, the receiver takes a message once.
        record = dict(message, sent={"peer": alias, "state": "queued", "at": now, "code": None, "reason": None})
        if route is None:
            record["sent"]["wire"] = linkwire.encode(linkwire.wrap(peer, node, "message", message)).decode("utf-8")
        else:
            record["sent"].update(via=route["bridge"],
                                  wire=_relay_wire(record, alias, route, parent, own_name=link.node_name(queue)))
        if remind:  # kept here only: the other machine never sees it, the answer comes back to this one
            record["sent"]["remind"] = dict(remind, since=now, at=now + remind["after"])
        link.save_sent(queue, record)
        _write_outbox(queue, record)
        _expect_waiter(args)
        return record
    finally:
        queue_store.release_owner_lock(guard, remove=False)


# Bridges to chat apps (docs/design/bridges.md) -----------------------------------------------------------------
# me@<bridge> is the one person whose chat was paired with that bridge's bot. What they write arrives through
# inbound/<bridge>/ and is admitted like any message; what a session sends them waits in outbox/<bridge>/ for
# _bridge-sync, which reports back with a receipt file.

GROUP = "group"  # group@<bridge>: the bridge's group, where every machine's bot reads (section 17)


def _paired_bridge(queue: Path, name: str, bridge_name: str) -> dict[str, object]:
    bridge = link.load_bridge(queue, bridge_name)
    if bridge is None:
        raise rules.Refused("unknown_peer", f"no bridge is named {bridge_name}; nothing was sent")
    if name not in (bridge.get("as"), GROUP):
        raise rules.Refused("unknown_name", f"the {bridge_name} bridge reaches {bridge.get('as')}@{bridge_name} (you, "
                                            f"privately or in your topic) and {GROUP}@{bridge_name} (the group); "
                                            "nothing was sent")
    if bridge.get("chat") is None:
        raise rules.Refused("unknown_peer", f"the {bridge_name} bridge is not paired yet: send its bot the /pair "
                                            "code `reins bridge telegram` printed; nothing was sent")
    return bridge


ATTACH_LIMIT = 10  # files with one message


def _checked_files(paths: Sequence[str]) -> list[Path]:
    """The files a session wants to send, checked before anything is admitted."""
    from . import telegram
    if len(paths) > ATTACH_LIMIT:
        raise rules.Refused("invalid_record", f"at most {ATTACH_LIMIT} files go with one message")
    files = []
    for text in paths:
        path = Path(text).expanduser().absolute()
        if not path.is_file():
            raise rules.Refused("invalid_record", f"{text} is not a file; nothing was sent")
        if path.stat().st_size > telegram.UPLOAD_LIMIT:
            raise rules.Refused("invalid_record", f"{text} is over 50 MB, the most a Telegram bot can send")
        files.append(path)
    return files


def _send_bridge(queue: Path, args: argparse.Namespace, name: str, bridge_name: str, *, subject: Optional[str],
                 body: str, reply_to: Optional[str], held: bool = False,
                 attachments: Sequence[str] = ()) -> dict[str, object]:
    rules.validate_body(body)
    files = _checked_files(attachments)
    queue_store.ensure_daemon_dirs(queue)
    guard = None if held else link.lock(queue)
    try:
        bridge = _paired_bridge(queue, name, bridge_name)
        sender_name, sender_harness = _sender(queue, args)
        remind = _expecting(args, sender_name)
        made_up = bool(files) and not body and not subject
        if made_up:
            subject = ", ".join(path.name for path in files)[:rules.SUBJECT_LIMIT]
        parent = None
        if reply_to is not None:
            parent = link.load_message(queue, reply_to)
            if parent is None or parent["local"].get("bridge") != bridge_name:
                raise rules.Refused("unknown_name", f"no message {reply_to} from {bridge_name} on this machine")
        limits = link.limits(queue)
        now = time.time()
        message = rules.new_message(
            node=link.node_id(queue), sender_name=sender_name, sender_harness=sender_harness, to=name,
            subject=subject if subject is not None else rules.subject_from(body, sender_name or rules.SHELL_SENDER),
            body=body, refs=[], wake="never", thread=parent["thread"] if parent else None,
            in_reply_to=str(parent["id"]) if parent else None, hop=int(parent["hop"]) + 1 if parent else 0,
            ttl_days=limits["ttl_days"], now=now)
        message["to"]["bridge"] = bridge_name
        while link.sent_path(queue, str(message["id"])).exists() or link.message_path(queue, str(message["id"])).exists():
            message["id"] = rules.new_message_id(now)
        label = f"{name}@{bridge_name}"
        thread = link.load_thread(queue, str(message["thread"]))
        rates = link.load_rates(queue)
        sender = str(sender_name or rules.SHELL_SENDER)
        _admit_limits(queue, dict(message, to=dict(message["to"], name=label)), thread, rates, limits, now,
                      waits_here=False)
        text = f"{subject}\n\n{body}" if subject and body else (body or subject or "")
        if made_up:
            text = ""  # files alone: a subject made up from their names is not worth a caption
        # A copy of each file: what goes out is what was named now, even if the original changes or goes.
        copies = []
        for number, path in enumerate(files, 1):  # a folder each: two files may share a name
            copy = link.attachments_dir(queue, bridge_name) / f"out-{message['id']}" / str(number) / path.name
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, copy)
            os.chmod(copy, 0o600)
            copies.append(str(copy))
        message["attachments"] = [Path(item).name for item in copies]
        place = (_group_placement(queue, _group_home(queue, bridge), sender_name, parent) if name == GROUP
                 else _placement(queue, bridge, sender_name, parent))
        wire = json.dumps({"id": message["id"], "text": text, "attachments": copies,
                           "reply_to": parent["local"].get("telegram_message_id") if parent else None,
                           **place}, ensure_ascii=False)
        _count(queue, thread, rates, sender, label, now)
        record = dict(message, sent={"bridge": bridge_name, "state": "queued", "at": now, "code": None,
                                     "reason": None, "wire": wire})
        # In a group, the session's own bot says it when that bot is there; else the room's main bot (section 23).
        speaker = rooms.speaker(queue, place["room"], sender_name) if place.get("room") is not None else None
        if speaker is not None and speaker != bridge_name:
            record["sent"]["via"] = speaker
        if remind:
            record["sent"]["remind"] = dict(remind, since=now, at=now + remind["after"])
        link.save_sent(queue, record)
        _write_outbox(queue, record)
        _expect_waiter(args)
        return record
    finally:
        queue_store.release_owner_lock(guard, remove=False)


def _placement(queue: Path, bridge: Mapping[str, object], sender: Optional[str],
               parent: Optional[Mapping[str, object]]) -> dict[str, object]:
    """Where a message to the person goes (section 15): empty for the private chat, else a room and its topic.

    A reply goes where its parent came from. A session other than the bridge's own writes in its topic of the
    bridge's first forum room, which _bridge-sync makes when it has none yet; the bridge's own session, a shell
    and a bridge without a forum room use the private chat.
    """
    if parent is not None:
        local = parent["local"]
        return {"room": local["room"], "topic": local.get("topic")} if local.get("room") is not None else {}
    if not sender or sender == bridge.get("to"):
        return {}
    state = link.load_rooms(queue, str(bridge["name"]))
    forums = sorted((room for room in state["rooms"].values()
                     if room.get("forum") and room.get("admin") and not rooms.is_extra(room)),
                    key=lambda room: float(room.get("since") or 0))
    if not forums:
        return {}
    room = forums[0]["id"]
    for binding in state["topics"].values():
        if binding.get("room") == room and binding.get("session") == sender:
            return {"room": room, "topic": None if binding.get("closed") else binding.get("topic")}
    return {"room": room, "topic": None, "create_topic": sender}


def _group_placement(queue: Path, bridge: Mapping[str, object], sender: Optional[str],
                     parent: Optional[Mapping[str, object]]) -> dict[str, object]:
    """Where group@<bridge> writes: after the message it answers; else in the sender's topic (made when it has
    none); the bridge's own session in the topic given to it when it has one, else like a shell in General; in a
    group without topics, in the group."""
    if parent is not None:
        local = parent["local"]
        if local.get("room") is None:
            raise rules.Refused("invalid_record", "that message came privately, so its answer goes privately: reply "
                                                  f"to {bridge.get('as')}@{bridge['name']}; nothing was sent")
        return {"room": local["room"], "topic": local.get("topic")}
    state = link.load_rooms(queue, str(bridge["name"]))
    accepted = sorted((room for room in state["rooms"].values() if not rooms.is_extra(room)),
                      key=lambda room: (not (room.get("forum") and room.get("admin")), float(room.get("since") or 0)))
    if not accepted:
        raise rules.Refused("unknown_peer", f"the {bridge['name']} bot is in no group yet: add it to one yourself; "
                                            "nothing was sent")
    room = accepted[0]
    if not (room.get("forum") and room.get("admin")) or not sender:
        return {"room": room["id"], "topic": None}
    if sender == bridge.get("to"):  # its own topic, if it was given one; it never makes one: General is its place
        for binding in state["topics"].values():
            if binding.get("room") == room["id"] and binding.get("session") == sender and not binding.get("closed"):
                return {"room": room["id"], "topic": binding.get("topic")}
        return {"room": room["id"], "topic": None}
    return _placement(queue, bridge, sender, None) or {"room": room["id"], "topic": None}


def _group_home(queue: Path, bridge: Mapping[str, object]) -> Mapping[str, object]:
    """The bridge whose groups group@<bridge> writes in: itself, or for a bot that is only an extra one in its
    groups, the main bridge there (section 23)."""
    state = link.load_rooms(queue, str(bridge["name"]))
    if any(not rooms.is_extra(room) for room in state["rooms"].values()):
        return bridge
    for room in state["rooms"].values():
        main = rooms.main_bridge(queue, room.get("id"))
        found = link.load_bridge(queue, main) if main else None
        if found is not None:
            return found
    return bridge


def _admit_from_bridge(queue: Path, bridge: Mapping[str, object], incoming: Mapping[str, object]) -> None:
    """Admit what the paired person wrote, for the bound session (or a topic's), exactly as `reins send` would."""
    name = str(bridge["name"])
    update = incoming.get("update_id")
    text = incoming.get("text")
    if not isinstance(update, int) or not isinstance(text, str):
        raise rules.Refused("invalid_record", "a bridge message needs its update id and text")
    files = [item for item in incoming.get("attachments") or [] if isinstance(item, dict)
             and isinstance(item.get("path"), str)][:rules.REFS_LIMIT]
    if not text.strip() and files:  # a photo or a file alone: say what it is, the file itself is the reference
        text = ", ".join(f"[{item.get('kind', 'file')}: {item.get('name')}]" for item in files)
    bot = incoming.get("bot") or bridge.get("bot")  # update ids count per bot: a new bot starts over
    local_id = "m-" + hashlib.sha256(f"bridge:{name}:{bot}:{update}".encode("utf-8")).hexdigest()[:16]
    guard = link.lock(queue)
    try:
        if link.load_message(queue, local_id) is not None:
            return  # the same update again, after a crash before the offset moved
        session = str(incoming.get("session") or bridge["to"])
        target = link.load_session(queue, session)
        if target is None:
            raise rules.Refused("unknown_name", f"the {name} bridge's session {session} is not registered any more; "
                                                f"run reins bridge telegram --name {name} --to <session> again"
                                                if session == bridge["to"] else f"the topic's session {session} is "
                                                "not registered any more")
        room = incoming.get("room")
        parent_id = link.load_sent_map(queue, name).get(_sent_key(room, incoming.get("reply_to")))
        parent = link.load_sent(queue, parent_id) if parent_id else None
        limits = link.limits(queue)
        now = time.time()
        from_bot = incoming.get("from_bot") if isinstance(incoming.get("from_bot"), dict) else None
        # Another machine's bot @ing this one in the group answers to group@<bridge>; the person, to me@<bridge>.
        as_name = GROUP if from_bot else str(bridge["as"])
        sender = f"{as_name}@{name}"
        subject = rules.subject_from(text, sender)  # from their words, not from the note before them
        if isinstance(incoming.get("note"), str):  # where in the group, or a topic nobody has yet: said in the text
            text = f"[{incoming['note']}]\n{text}"
        message = rules.new_message(
            node=link.node_id(queue), sender_name=as_name, sender_harness="telegram", to=session,
            subject=subject, body=text[:rules.BODY_LIMIT],
            refs=[{"kind": "path", "path": str(item["path"])} for item in files], wake="resume",
            thread=parent["thread"] if parent else None, in_reply_to=parent["id"] if parent else None,
            # A person's message never counts towards a reply loop; a bot's answer is one more step of it.
            hop=int(parent["hop"]) + 1 if from_bot and parent else 0, ttl_days=limits["ttl_days"], now=now)
        message["id"] = local_id
        wake = "never" if bridge.get("wake") == "never" else _default_wake(target)
        _admit(queue, message, target, wake=wake, sender=sender, limits=limits, now=now,
               local={"bridge": name, "telegram_message_id": incoming.get("message_id"), "room": room,
                      "topic": incoming.get("topic"), "mark": "due",
                      # another machine's agent, never the person: not their words nor their approval
                      **({"from_bot": {"bot": str(from_bot.get("bot")), "machine": str(from_bot.get("machine"))}}
                         if from_bot else {})})
        if not from_bot:  # the person's own "允许 CODE": that call of the session may run (engine/approvals.py)
            from . import approvals
            for value in approvals.codes_in(str(incoming.get("text"))):
                approvals.grant(queue, session, value, sender)
    finally:
        queue_store.release_owner_lock(guard, remove=False)


def _sent_key(room: object, message_id: object) -> str:
    """A chat message's key in the sent map: message ids count per chat, so a room's carry the room."""
    return str(message_id) if room is None else f"{room}:{message_id}"


SENT_MAP_KEPT = 50000  # Telegram message ids remembered per bridge, so a reply to an old report keeps its thread


def _admit_relay(queue: Path, bridge: Mapping[str, object], incoming: Mapping[str, object]) -> None:
    """A message another machine's bot put in a shared room for this one (section 13)."""
    node, message = incoming.get("node"), incoming.get("message")
    if not isinstance(node, str) or not isinstance(message, dict):
        raise rules.Refused("invalid_record", "a relayed message needs its machine and its record")
    peer = next((item for item in link.peers(queue) if item.get("node") == node and item.get("state") == "active"), None)
    if peer is None:
        alias = rooms.machine_alias(queue, node, incoming.get("machine"), incoming.get("from_bot"))
        peer = {"alias": alias, "node": node}
    _admit_remote(queue, peer, _own_node(queue), message,
                  relay={"via": str(bridge["name"]), "room": incoming.get("room"), "topic": incoming.get("topic"),
                         "room_message_id": incoming.get("message_id")})


def _queue_relay_receipt(queue: Path, bridge_name: str, record: Mapping[str, object], exc: rules.Refused) -> None:
    """Send a one-way rejection receipt back in the room for an actionable delivery failure.

    Never bounces rate/hop limits, identity mismatches, messages not addressed to this node, or peers that
    did not advertise ``receipt`` support in their room greeting (keeps 0.16.3 peers free of stray replies).
    """
    if exc.code not in ("unknown_name", "expired", "unsupported_capability", "invalid_record"):
        return
    message = record.get("message")
    from_bot, room, sender_node = record.get("from_bot"), record.get("room"), record.get("node")
    if (not isinstance(message, dict) or not isinstance(from_bot, str) or not from_bot or room is None
            or not isinstance(sender_node, str)):
        return
    message_id = message.get("id")
    if not rules.is_message_id(message_id):
        return
    if not rooms.supports_feature(queue, bridge_name, sender_node, "receipt"):
        return
    own_node = _own_node(queue)
    sender, target = message.get("from"), message.get("to")
    if (not isinstance(sender, dict) or sender.get("node") != sender_node
            or not isinstance(target, dict) or target.get("node") != own_node):
        return
    try:
        to_name = rules.validate_name(target.get("name"))
    except rules.Refused:
        to_name = None
    recipient = f"{to_name}@{link.node_name(queue)}" if to_name else None
    payload = {
        "kind": "relay_receipt", "id": str(message_id), "room": room, "topic": record.get("topic"),
        "reply_to": record.get("message_id"), "to_bot": from_bot,
        "state": "expired" if exc.code == "expired" else "rejected",
        "code": exc.code, "reason": _short(str(exc), 300) or exc.code, "recipient": recipient,
    }
    receipt_key = linkwire.local_root(sender_node, str(message_id))
    link.spool_write(link.outbox(queue, bridge_name), f"k-rcpt-{receipt_key}.json",
                     json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def _import_relay_receipt(queue: Path, incoming: Mapping[str, object]) -> None:
    """Record a rejection receipt returned through a shared room, and notify the local sending session once."""
    node, receipt = incoming.get("node"), incoming.get("receipt")
    if not isinstance(node, str) or not isinstance(receipt, dict):
        raise rules.Refused("invalid_record", "a relay receipt needs its machine and its record")
    message_id, state = receipt.get("id"), receipt.get("state")
    if not rules.is_message_id(message_id) or state not in ("rejected", "expired"):
        raise rules.Refused("invalid_record", "a relay receipt needs a message id and a rejection state")
    now = time.time()
    bounced: Optional[dict[str, object]] = None
    guard = link.lock(queue)
    try:
        record = link.load_sent(queue, str(message_id))
        if record is None or (record.get("to") or {}).get("node") != node:
            return
        if linkwire.moves_forward(record["sent"], str(state), now):
            record["sent"].update(state=state, at=now, code=_short(receipt.get("code"), 64),
                                  reason=_short(receipt.get("reason"), 500))
            if isinstance(record["sent"].get("remind"), dict) and not record["sent"]["remind"].get("done"):
                record["sent"]["remind"]["done"] = now
            link.save_sent(queue, record)
            bounced = dict(record)
    finally:
        queue_store.release_owner_lock(guard, remove=False)
    if bounced is not None:
        _bounce_sender(queue, bounced)


def _bounce_sender(queue: Path, record: Mapping[str, object]) -> None:
    """Tell the local sending session, once, that its remote message was not delivered."""
    sender = (record.get("from") or {}).get("name")
    if not isinstance(sender, str) or not sender or link.load_session(queue, sender) is None:
        return
    sent = record.get("sent") or {}
    peer = sent.get("peer") or sent.get("bridge") or "another machine"
    to = f"{(record.get('to') or {}).get('name')}@{peer}"
    node = (record.get("to") or {}).get("node")
    state = str(sent.get("state") or "rejected")
    code = sent.get("code")
    reason = _short(sent.get("reason"), 200) or f"the receiving machine marked it {state}"
    where = f" (node {node})" if isinstance(node, str) and node and peer != node else ""
    code_text = f" ({code})" if isinstance(code, str) and code else ""
    subject = f"Undelivered message to {to}"
    body = (f"Your message {record['id']} to {to}{where} (\"{record.get('subject')}\") was not delivered{code_text}: "
            f"\"{reason}\" (the other machine's words).\n\nCheck the recipient session name and target machine (`reins link list` / "
            "`reins session list`), or tell your user.")
    try:
        send(queue, argparse.Namespace(agent=None, session=None, queue_dir=str(queue), reins_notice=True),
             sender, subject=subject, body=body, refs=[])
    except (rules.Refused, OSError) as exc:
        print(f"reins: warning: could not notify {sender} that {record.get('id')} was {state}: {exc}", file=sys.stderr)


def _bridge_receipt(queue: Path, bridge: Mapping[str, object], receipt: Mapping[str, object]) -> None:
    name = str(bridge["name"])
    message_id, state = receipt.get("id"), receipt.get("state")
    if not rules.is_message_id(message_id) or state not in ("published", "failed"):
        raise rules.Refused("invalid_record", "a bridge receipt needs a message id and a state")
    guard = link.lock(queue)
    try:
        record = link.load_sent(queue, str(message_id))
        if record is None or not (record["sent"].get("bridge") or record["sent"].get("via")):
            return  # any bridge here may say it: an extra bot's message goes by the main bot once it left
        if record["sent"].get("state") == "queued":
            record["sent"].update(state=state, at=time.time(), code=_short(receipt.get("code"), 64),
                                  reason=_short(receipt.get("reason"), 500))
            link.save_sent(queue, record)
        ids = [item for item in receipt.get("telegram_ids") or [] if isinstance(item, int)]
        if ids:
            sent_map = link.load_sent_map(queue, name)
            sent_map.update({_sent_key(receipt.get("room"), item): str(message_id) for item in ids})
            link.save_sent_map(queue, name, dict(list(sent_map.items())[-SENT_MAP_KEPT:]))
    finally:
        queue_store.release_owner_lock(guard, remove=False)


def import_bridges(queue: Path) -> None:
    """Tower hook: admit what the bridges' pollers fetched, and record what their senders did."""
    for bridge in link.bridges(queue):
        name = str(bridge.get("name"))
        for path in link.spool_files(link.inbound(queue, name), 200):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(record, dict):
                    raise ValueError("not an object")
                if record.get("bot") != str(bridge.get("bot_id")):
                    # Fetched through the bot this bridge used before: it belongs to that pairing, not this one.
                    raise ValueError(f"it came through another bot than @{bridge.get('bot')}, which the bridge uses now")
                if record.get("kind") == "message":
                    _admit_from_bridge(queue, bridge, record)
                elif record.get("kind") == "relay":
                    try:
                        _admit_relay(queue, bridge, record)
                    except rules.Refused as exc:
                        _queue_relay_receipt(queue, name, record, exc)
                        raise
                elif record.get("kind") == "relay_receipt":
                    _import_relay_receipt(queue, record)
                elif record.get("kind") == "receipt":
                    _bridge_receipt(queue, bridge, record)
                elif record.get("kind") == "notice":
                    team.notice(queue, rules.validate_name(record.get("session")), str(record.get("subject"))[:200],
                                str(record.get("body"))[:rules.BODY_LIMIT])
            except FileNotFoundError:
                continue
            except OSError as exc:
                print(f"reins: warning: could not import {path.name} from the {name} bridge: {exc}", file=sys.stderr)
                continue  # try again next round
            except (rules.Refused, ValueError, KeyError, TypeError) as exc:
                guard = link.lock(queue)
                try:
                    link.save_alert(queue, f"bridge:{name}:{path.name}", {
                        "at": results.timestamp(time.time()), "kind": "link", "thread": None, "from": name,
                        "to": "this machine", "reason": f"a message from the {name} bridge was not delivered: {exc}"})
                finally:
                    queue_store.release_owner_lock(guard, remove=False)
            link.spool_remove(path)


def _write_outbox(queue: Path, record: dict[str, object]) -> None:
    """Put a sent message's file in its outbox, then drop the copy the record kept for that."""
    sent = record["sent"]
    where = str(sent.get("via") or sent.get("peer") or sent.get("bridge"))
    link.spool_write(link.outbox(queue, where), f"{record['id']}.json", str(sent["wire"]).encode("utf-8"))
    sent.pop("wire", None)
    link.save_sent(queue, record)


def _receipt(queue: Path, peer: Mapping[str, object], node: str, message_id: str, state: str, *,
             code: Optional[str] = None, reason: Optional[str] = None) -> None:
    at = time.time()
    record = linkwire.wrap(peer, node, "receipt", {"id": message_id, "state": state, "at": at, "code": code,
                                                   "reason": reason})
    link.spool_write(link.outbox(queue, str(peer["alias"])), linkwire.receipt_name(message_id, state, int(at * 1000)),
                     linkwire.encode(record))


def _short(value: object, limit: int) -> Optional[str]:
    return str(value)[:limit] if isinstance(value, str) and value.isprintable() else None


def _checked_remote(peer: Mapping[str, object], node: str, message: Mapping[str, object]) -> dict[str, object]:
    """The fields a message from another machine must have; nothing it claims about this node is trusted."""
    if message.get("schema") != rules.MESSAGE_SCHEMA or not rules.is_message_id(message.get("id")):
        raise rules.Refused("invalid_record", "not a reins.message/1 record")
    sender, target = message.get("from"), message.get("to")
    if not isinstance(sender, dict) or sender.get("node") != peer["node"]:
        raise rules.Refused("identity_mismatch", "the message claims another sending machine")
    if not isinstance(target, dict) or target.get("kind") != "session_name" or target.get("node") != node:
        raise rules.Refused("invalid_record", "the message is addressed to another machine")
    rules.validate_name(target.get("name"))
    if sender.get("name") is not None:
        rules.validate_name(sender.get("name"))
    if sender.get("harness") is not None and _short(sender.get("harness"), 32) is None:
        raise rules.Refused("invalid_record", "the sender's harness is not a short printable name")
    if not rules.is_thread_id(message.get("thread")) or not isinstance(message.get("hop"), int) or message["hop"] < 0:
        raise rules.Refused("invalid_record", "the message has no usable thread or hop")
    if message.get("in_reply_to") is not None and not rules.is_message_id(message.get("in_reply_to")):
        raise rules.Refused("invalid_record", "in_reply_to is not a message id")
    if message.get("wake") not in rules.WAKE_MODES:
        raise rules.Refused("invalid_record", "unknown wake")
    rules.validate_subject(message.get("subject"))
    rules.validate_body(message.get("body"))
    rules.validate_refs(message.get("refs"))
    for field in ("created_at", "expires_at"):
        if _short(message.get(field), 40) is None:
            raise rules.Refused("invalid_record", f"the message has no usable {field}")
    if message.get("requires") != []:
        raise rules.Refused("unsupported_capability", "the message requires capabilities this machine does not offer")
    return dict(message)


def _admit_remote(queue: Path, peer: Mapping[str, object], node: str, incoming: Mapping[str, object],
                  relay: Optional[Mapping[str, object]] = None) -> None:
    """Admit one message from another machine, exactly as `reins send` would, or raise Refused.

    ``relay``: it came through a shared room (where in the room, kept for a reply), not the pairing. The same
    message may come both ways; whichever is first counts and the other is a repeat.
    """
    message = _checked_remote(peer, node, incoming)
    alias = str(peer["alias"])
    origin_id = str(message["id"])
    local_id = linkwire.local_root(str(peer["node"]), origin_id)
    digest = linkwire.digest(incoming)
    guard = link.lock(queue)
    try:
        existing = link.load_message(queue, local_id)
        if existing is not None:
            if relay is not None or existing["local"].get("via") or existing["local"].get("digest") == digest:
                return  # a repeat: the forwarded receipt goes out again, nothing else happens
            raise rules.Refused("id_conflict", f"{origin_id} already arrived from {alias} with other content")
        name = str(message["to"]["name"])
        target = link.load_session(queue, name)
        if target is None:
            raise rules.Refused("unknown_name", f"no session is named {name} on the receiving machine")
        if message.get("in_reply_to") is not None:
            parent = link.load_sent(queue, str(message["in_reply_to"]))
            if (parent is None or (parent.get("to") or {}).get("node") != peer["node"]
                    or parent.get("thread") != message["thread"]
                    or message["hop"] != int(parent.get("hop") or 0) + 1):
                raise rules.Refused("invalid_record", f"a reply must answer a message this machine sent to {alias}, "
                                                      "one hop further on the same thread")
        elif message["hop"] != 0:
            raise rules.Refused("invalid_record", "a message that answers nothing starts a thread at hop 0")
        limits = link.limits(queue)
        now = time.time()
        expires = results.seconds(message.get("expires_at"))
        if expires is not None and now >= expires:
            raise rules.Refused("expired", "the message expired before it reached this machine")
        message.update(id=local_id, origin_id=origin_id, expires_at=results.timestamp(now + limits["ttl_days"] * 86400))
        asked = message.get("wake_asked") is True
        wake = str(message["wake"]) if asked else _default_wake(target)
        note = None
        if wake == "resume" and peer.get("wake") == "never":  # this machine's choice for that peer
            wake = "never"
            if asked:
                note = f"messages from {alias} do not start a closed session here, so this one waits for it to open"
        # The limits count the machine, not the name it claims, so a peer cannot get around them by renaming.
        _admit(queue, message, target, wake=wake, sender=f"@{alias}", limits=limits, now=now, note=note,
               local={"peer": alias, "digest": digest, **(relay or {})})
        link.save_reported(queue, local_id, "forwarded")
    finally:
        queue_store.release_owner_lock(guard, remove=False)


def _import_receipt(queue: Path, peer: Mapping[str, object], body: Mapping[str, object]) -> None:
    message_id, state, at = body.get("id"), body.get("state"), body.get("at")
    if not rules.is_message_id(message_id) or state not in linkwire.RECEIPT_STATES \
            or not isinstance(at, (int, float)) or isinstance(at, bool):
        raise rules.Refused("invalid_record", "a receipt needs a message id, a known state and a time")
    bounced: Optional[dict[str, object]] = None
    guard = link.lock(queue)
    try:
        record = link.load_sent(queue, str(message_id))
        if record is None or (record.get("to") or {}).get("node") != peer["node"]:
            return  # long gone here, or never sent to this machine
        if linkwire.moves_forward(record["sent"], str(state), float(at)):
            record["sent"].update(state=state, at=float(at), code=_short(body.get("code"), 64),
                                  reason=_short(body.get("reason"), 500))
            if state in ("rejected", "expired") and isinstance(record["sent"].get("remind"), dict) \
                    and not record["sent"]["remind"].get("done"):
                record["sent"]["remind"]["done"] = float(at)
            link.save_sent(queue, record)
            if state in ("rejected", "expired"):
                bounced = dict(record)
    finally:
        queue_store.release_owner_lock(guard, remove=False)
    if bounced is not None:
        _bounce_sender(queue, bounced)


def _import_names(queue: Path, peer: Mapping[str, object], body: Mapping[str, object]) -> None:
    at = body.get("at")
    if not isinstance(at, (int, float)) or isinstance(at, bool):
        raise rules.Refused("invalid_record", "a names file needs its time")
    names = []
    for item in body.get("names") or []:
        if isinstance(item, dict) and _short(item.get("harness"), 32) is not None:
            try:
                names.append({"name": rules.validate_name(item.get("name")), "harness": str(item["harness"])})
            except rules.Refused:
                continue
    guard = link.lock(queue)
    try:
        current = link.load_record(link.names_path(queue, str(peer["alias"]))) or {}
        if isinstance(current.get("at"), (int, float)) and current["at"] >= at:
            return  # an older list, replayed or late: the newer one stays
        link.save_names(queue, str(peer["alias"]), {"names": names[:1000], "at": float(at)})
    finally:
        queue_store.release_owner_lock(guard, remove=False)


def _own_node(queue: Path) -> str:
    guard = link.lock(queue)
    try:
        return link.node_id(queue)
    finally:
        queue_store.release_owner_lock(guard, remove=False)


def import_inbound(queue: Path) -> None:
    """Tower hook: admit what _link-sync fetched. Every file is checked again; a bad one is set aside.

    A pairing that ends (a bye, or a host that no longer knows it) is forgotten only after everything
    already fetched from it has been imported.
    """
    peers = [peer for peer in link.peers(queue) if peer.get("state") in ("active", "gone")]
    if not any(peer.get("state") == "gone" or link.spool_files(link.inbound(queue, str(peer["alias"])), 1)
               for peer in peers):
        return
    node = _own_node(queue)
    for peer in peers:
        alias = str(peer["alias"])
        bye = peer.get("state") == "gone"
        for path in link.spool_files(link.inbound(queue, alias), 200):
            try:
                data = path.read_bytes()
            except FileNotFoundError:
                continue
            try:
                record = linkwire.unwrap(peer, node, data)
                kind, body = record["kind"], record["body"]
                if kind == "message":
                    try:
                        _admit_remote(queue, peer, node, body)
                        _receipt(queue, peer, node, str(body["id"]), "forwarded")
                    except rules.Refused as exc:
                        if not rules.is_message_id(body.get("id")):
                            raise
                        _receipt(queue, peer, node, str(body["id"]), "expired" if exc.code == "expired" else "rejected",
                                 code=exc.code, reason=str(exc))
                elif kind == "receipt":
                    _import_receipt(queue, peer, body)
                elif kind == "names":
                    _import_names(queue, peer, body)
                elif kind == "bye":
                    bye = True
                elif kind == "welcome":
                    joining.welcomed(queue, alias, body)
                elif kind == "team":
                    team.serve(queue, peer, node, body)
                elif kind == "team_answer":
                    team.take_answer(queue, peer, body)
            except (rules.Refused, KeyError, TypeError, ValueError) as exc:
                link.spool_write(link.quarantine(queue, alias), path.name, data)
                guard = link.lock(queue)
                try:
                    link.save_alert(queue, f"link:{alias}:{path.name}", {
                        "at": results.timestamp(time.time()), "reason": f"a file from {alias} was set aside: {exc}",
                        "kind": "link", "thread": None, "from": alias, "to": "this machine"})
                finally:
                    queue_store.release_owner_lock(guard, remove=False)
            except OSError as exc:
                print(f"reins: warning: could not import {path.name} from {alias}: {exc}", file=sys.stderr)
                continue  # try again next round
            link.spool_remove(path)
        if bye and not link.spool_files(link.inbound(queue, alias), 1):
            peering.forget(queue, alias)
            print(f"reins: {alias} unpaired from this machine", file=sys.stderr)


def _names(queue: Path) -> list[dict[str, str]]:
    return sorted(({"name": str(item["name"]), "harness": str(item["harness"])} for item in link.sessions(queue)),
                  key=lambda item: item["name"])


def report(queue: Path, *, now: Optional[float] = None) -> None:
    """Tower hook: tell each paired machine what became of its messages, and which names live here."""
    global _last_reported
    moment = time.time() if now is None else now
    if now is None and moment - _last_reported < REPORT_INTERVAL:
        return
    _last_reported = moment
    if link.bridges(queue):
        _marks(queue)
    paired = {str(peer["alias"]): peer for peer in link.peers(queue) if peer.get("state") == "active"}
    if not paired:
        return
    node = _own_node(queue)
    names = _names(queue)
    digest = linkwire.digest({"names": names})
    for alias, peer in paired.items():
        key = f"names-{alias}"
        if "names" in (peer.get("features") or []) and link.load_reported(queue, key) != f"{peer['pair']}:{digest}":
            link.spool_write(link.outbox(queue, alias), f"n-{int(moment * 1000)}.json",
                             linkwire.encode(linkwire.wrap(peer, node, "names", {"names": names, "at": moment})))
            link.save_reported(queue, key, f"{peer['pair']}:{digest}")
    for message in link.all_messages(queue):
        alias = message["local"].get("peer")
        if not alias or alias not in paired:
            continue
        try:
            reported = link.load_reported(queue, str(message["id"]))
            if reported in linkwire.TERMINAL:
                continue
            state = state_of(queue, message)
            if state != "queued" and state != reported:
                _receipt(queue, paired[alias], node, str(message["origin_id"]), state)
                link.save_reported(queue, str(message["id"]), state)
        except (KeyError, TypeError, OSError, rules.Refused) as exc:
            print(f"reins: warning: could not report message {message.get('id')}: {exc}", file=sys.stderr)


def reply(queue: Path, args: argparse.Namespace, parent_id: str, *, subject: Optional[str], body: str,
          refs: list[dict[str, str]], wake: Optional[str] = None, attachments: Sequence[str] = ()) -> dict[str, object]:
    parent = link.load_message(queue, parent_id)
    if parent is None:
        raise rules.Refused("unknown_name", f"no message {parent_id} on this machine")
    sender = parent["from"].get("name")
    if not isinstance(sender, str):
        raise rules.Refused("unknown_name", f"{parent_id} was sent from a shell, so there is nobody to reply to")
    current = current_session(args)
    if current != (parent["local"]["harness"], parent["local"]["session"]):
        raise rules.Refused("permission_denied", f"{parent_id} was sent to {parent['to']['name']}; only that session can reply")
    if subject is None and isinstance(parent.get("subject"), str):
        subject = parent["subject"] if parent["subject"].startswith("Re: ") else f"Re: {parent['subject']}"
        if len(subject) > rules.SUBJECT_LIMIT:
            subject = subject[:rules.SUBJECT_LIMIT - 3] + "..."
    peer = parent["local"].get("peer") or parent["local"].get("bridge")
    to = f"{sender}@{peer}" if peer else sender
    return send(queue, args, to, subject=subject, body=body, refs=refs, wake=wake, reply_to=parent_id,
                attachments=attachments)


def _live_only(harness: str) -> bool:
    return getattr(get_agent(harness), "callback_delivery", "resume") == "live"


def _managed_pi(target: Mapping[str, object]) -> bool:
    """Whether this Pi session was opened by `reins pi`, the only kind that may be resumed offline."""
    probe = {"agent": "pi", "target": targets.session(str(target.get("session"))), **dict(target.get("route") or {})}
    try:
        return pi_channel.owner_record(probe)[1].get("managed") is True
    except (OSError, ValueError, KeyError):
        return False


def _default_wake(target: Mapping[str, object]) -> str:
    """What a message may do when the sender does not say: what a job result would.

    Codex stays on its queue: only that reaches an open Codex in its own turn, and
    nothing tells an open thread from a closed one, so a resume could be a second writer.
    """
    harness = str(target["harness"])
    if harness == "claude" or (harness == "agy" and not _live_only(harness)) or (harness == "pi" and _managed_pi(target)):
        return "resume"
    return "never"


def _expect_waiter(args: argparse.Namespace) -> None:
    """A live session that just registered or sent is about to wait; don't resume next to it first."""
    if getattr(args, "reins_notice", False):
        return
    current = current_session(args)
    if (current is None or getattr(args, "session", None) or claude_session.live_wait_agent(current[0]) is None
            or os.environ.get(claude_session.RESUMED_TARGET_ENV, "").strip()):
        return
    claude_session.expect_live_waiter(current[1], claude_session.live_wait_grace(os.environ), agent=current[0])


def _callback_mode(harness: str, wake: str) -> str:
    """Never starts a process: Codex keeps it in its queue, Claude in the inbox, Pi waits for its mailbox.

    DSH stays "cli" for any wake: the daemon never resumes a live-only agent.
    """
    if wake == "never" and harness == "codex":
        return "codex-queue"
    if wake == "never" and harness in ("claude", "agy"):
        return "manual"
    return "cli"


def _queue_callback(queue: Path, message: Mapping[str, object], environment: Optional[Mapping[str, str]]) -> None:
    local = message["local"]
    harness, wake = str(local["harness"]), str(local["wake"])
    callback = str(local["callback"])
    route = dict(local["route"])
    mode = _callback_mode(harness, wake)
    message_id = str(message["id"])
    details = queue.absolute() / "details" / f"{callback}.md"
    text = rules.body_text(message)
    if local.get("note"):
        text = f"Note from Reins: {local['note']}.\n\n{text}"
    queue_store.write_private_text(details, text)
    replyable = isinstance(message["from"].get("name"), str)
    prompt = envelope.render_message(
        message, callback, details, dispatch.ack_command(queue, callback),
        (dispatch.session_command(queue, "reply", message_id) + ' --message "..."') if replyable else None,
        keep_listening=claude_session.live_wait_agent(harness) is not None and not claude_session.hook_delivers(harness),
        read_command=dispatch.session_command(queue, "readmsg", callback))
    sender = message["from"]
    request: dict[str, object] = {
        "schema": records.CALLBACK_SCHEMA, "id": callback, "created_at": time.time(), "cwd": str(local["cwd"]),
        "agent": harness, "target": targets.session(str(local["session"])),
        "origin": targets.origin(str(sender.get("harness") or "shell"), str(sender.get("name") or rules.SHELL_SENDER),
                                 str(local["cwd"]), "reins send"),
        "prompt": prompt, "prompt_compact": prompt, "prompt_format": envelope.FORMAT,
        "prompt_details_path": str(details), "task": f"message from {sender.get('name') or rules.SHELL_SENDER}: {message['subject']}",
        "exit_code": None, "message": None, "message_id": message_id, "thread": message["thread"], "wake": wake,
        "details_required": True, "queue_dir": str(queue), "link_dir": str(layout.link_root(queue)),
        "lifecycle_state": "pending", "callback_mode": mode,
        "callback_origin": "other",
        **{key: value for key, value in route.items() if key in routes.ROUTE_FIELDS
           and (harness == "pi" or mode == "codex-queue")},
        **{key: route[key] for key in ("approvals_reviewer", "approval_policy", "sandbox_mode", "permission_mode") if key in route},
    }
    request["requires"] = capabilities.required_for(request)
    if environment and mode != "manual":
        resume_environment.capture(queue, callback, environment)
    queue_store.write_request(layout.request_path(queue, "pending", callback), request)


def state_of(queue: Path, message: Mapping[str, object]) -> str:
    """What is known about a message. "published" means handed to the session's channel, not read."""
    callback = str(message["local"]["callback"])
    if layout.ack_path(queue, callback).exists():
        return "acked"
    tombstone = link.load_record(layout.request_path(queue, "canceled", callback))
    if tombstone is not None:
        return "expired" if tombstone.get("cancel_message") == EXPIRED_NOTE else "canceled"
    if layout.request_path(queue, "done", callback).exists():
        return "acked"
    failed = link.load_record(layout.request_path(queue, "failed", callback))
    if failed is not None:
        return "unknown" if failed.get("retain_target_lease") is True else "failed"
    for name in ("pending", "running"):
        request = link.load_record(layout.request_path(queue, name, callback))
        if request is not None and any(request.get(key) for key in ("live_delivered_at", "pi_published_at")):
            return "published"
    return "queued"


def summary(queue: Path, message: Mapping[str, object]) -> dict[str, object]:
    if isinstance(message.get("sent"), dict):  # to another machine: its state is what the receipts said
        sent = message["sent"]
        return {"id": message["id"], "callback": None, "state": sent.get("state"), "from": rules.sender_text(message),
                "to": f"{message['to']['name']}@{sent.get('peer') or sent.get('bridge')}", "subject": message["subject"],
                "thread": message["thread"], "hop": message["hop"], "in_reply_to": message.get("in_reply_to"),
                "created_at": message["created_at"], "expires_at": message["expires_at"], "wake": message.get("wake"),
                "note": sent.get("reason")}
    local = message["local"]
    return {"id": message["id"], "callback": local["callback"], "state": state_of(queue, message),
            "from": rules.sender_text(message), "to": message["to"]["name"], "subject": message["subject"],
            "thread": message["thread"], "hop": message["hop"], "in_reply_to": message.get("in_reply_to"),
            "created_at": message["created_at"], "expires_at": message["expires_at"], "wake": local["wake"],
            "note": local.get("note")}


def read_text(queue: Path, reference: str) -> str:
    """What `reins readmsg` prints: the message as its session was given it (a note from Reins, then the
    validated header and the fenced body)."""
    message = resolve(queue, reference)
    callback = (message.get("local") or {}).get("callback")
    details = queue.absolute() / "details" / f"{callback}.md" if isinstance(callback, str) else None
    if details is not None and details.is_file():
        return details.read_text(encoding="utf-8")
    return rules.body_text(message)


def resolve(queue: Path, reference: str) -> dict[str, object]:
    """The message named by its ID or by its callback ID, as copied from an envelope."""
    root = ids.root_of(reference)
    message = link.load_message(queue, root) or (link.load_sent(queue, root) if rules.is_message_id(root) else None)
    if message is None:
        raise rules.Refused("unknown_name", f"no message {reference} on this machine")
    return message


def alerts(queue: Path) -> list[dict[str, object]]:
    return link.alerts(queue)


def maintain(queue: Path, *, now: Optional[float] = None) -> None:
    """Tower hook: finish an interrupted admission, expire what was never read and drop what is long settled."""
    global _last_maintained
    moment = time.time() if now is None else now
    if now is None and moment - _last_maintained < MAINTAIN_INTERVAL:
        return
    _last_maintained = moment
    limits = link.limits(queue)
    for message in link.all_messages(queue):
        try:
            callback = str(message["local"]["callback"])
            expires = results.seconds(message.get("expires_at"))
            if not _has_callback(queue, callback):
                guard = link.lock(queue)  # the admitting process may still be between its two writes
                try:
                    if not _has_callback(queue, callback):
                        _queue_callback(queue, message, link.load_session_environment(queue, str(message["local"]["name"])))
                finally:
                    queue_store.release_owner_lock(guard, remove=False)
            state = state_of(queue, message)
            if state in UNREAD_STATES and expires is not None and moment >= expires:
                recovery.cancel_one(queue, callback, EXPIRED_NOTE)
            elif state not in UNREAD_STATES and expires is not None and moment - expires >= limits["retention_days"] * 86400:
                link.remove_message(queue, str(message["id"]))
                link.remove_reported(queue, str(message["id"]))
                try:
                    (queue / "details" / f"{callback}.md").unlink()
                except OSError:
                    pass
        except (KeyError, TypeError, OSError, rules.Refused) as exc:
            print(f"reins: warning: could not maintain message {message.get('id')}: {exc}", file=sys.stderr)
    for record in link.all_sent(queue):
        try:
            sent = record["sent"]
            expires = results.seconds(record.get("expires_at"))
            if expires is None:
                continue
            if sent.get("wire") is not None:  # the sender died between its two writes
                guard = link.lock(queue)
                try:
                    current = link.load_sent(queue, str(record["id"]))
                    if current is not None and current["sent"].get("wire") is not None:
                        _write_outbox(queue, current)
                finally:
                    queue_store.release_owner_lock(guard, remove=False)
                continue
            waiting = link.outbox(queue, str(sent.get("via") or sent.get("peer") or sent.get("bridge"))) / f"{record['id']}.json"
            if sent.get("state") == "queued" and moment >= expires and waiting.exists():
                # Still here, so it never reached the other machine. Once it has left, only receipts decide.
                guard = link.lock(queue)
                try:
                    current = link.load_sent(queue, str(record["id"]))
                    if current is not None and current["sent"].get("state") == "queued" and waiting.exists():
                        link.spool_remove(waiting)
                        current["sent"].update(state="expired", at=moment, reason="never reached the other machine")
                        link.save_sent(queue, current)
                finally:
                    queue_store.release_owner_lock(guard, remove=False)
            elif moment - expires >= limits["retention_days"] * 86400:
                link.remove_sent(queue, str(record["id"]))
        except (KeyError, TypeError, OSError, rules.Refused) as exc:
            print(f"reins: warning: could not maintain sent message {record.get('id')}: {exc}", file=sys.stderr)
    _reroute(queue, moment)
    _prune_attachments(queue, moment, (limits["ttl_days"] + limits["retention_days"]) * 86400)
    _remind(queue, moment)
    for thread in link.all_threads(queue):
        if isinstance(thread.get("last_at"), (int, float)) and moment - thread["last_at"] >= limits["retention_days"] * 86400:
            link.remove_thread(queue, str(thread["id"]))


def _reroute(queue: Path, moment: float) -> None:
    """Messages waiting for a pairing that has failed for over LINK_GRACE go through a shared room instead.
    If the pairing had already taken one, the other machine gets it twice and keeps one."""
    for peer in link.peers(queue):
        alias = str(peer["alias"])
        if peer.get("state") != "active" or not _link_down(queue, alias, moment):
            continue
        waiting = [path for path in link.spool_files(link.outbox(queue, alias), 200) if rules.is_message_id(path.stem)]
        route = _room_route(queue, alias, str(peer["node"])) if waiting else None
        if route is None:
            continue
        guard = link.lock(queue)
        try:
            for path in waiting:
                record = link.load_sent(queue, path.stem)
                if record is None or record["sent"].get("state") != "queued" or record["sent"].get("via"):
                    continue
                parent = (link.load_message(queue, linkwire.local_root(str(peer["node"]), str(record["in_reply_to"])))
                          if record.get("in_reply_to") else None)  # in_reply_to names the other machine's id
                record["sent"].update(via=route["bridge"],
                                      wire=_relay_wire(record, alias, route, parent, own_name=link.node_name(queue)))
                link.save_sent(queue, record)
                _write_outbox(queue, record)
                link.spool_remove(path)
        finally:
            queue_store.release_owner_lock(guard, remove=False)


def _marks(queue: Path) -> None:
    """👀 on each message from a chat app once it reached its session: shown in its window or handed to it."""
    for message in link.all_messages(queue):
        local = message["local"]
        if local.get("mark") != "due":
            continue
        callback = str(local["callback"])
        state = state_of(queue, message)
        reached = state in ("published", "acked") or (
            state == "queued" and layout.request_path(queue, "running", callback).exists())
        if state == "queued" and not reached:
            continue  # still on its way
        guard = link.lock(queue)
        try:
            current = link.load_message(queue, str(message["id"]))
            if current is None or current["local"].get("mark") != "due":
                continue
            bridge = link.load_bridge(queue, str(local.get("bridge")))
            if reached and bridge is not None and local.get("telegram_message_id") is not None:
                room = local.get("room") if local.get("room") is not None else bridge.get("chat")
                link.spool_write(link.outbox(queue, str(bridge["name"])), f"k-{message['id']}.json",
                                 json.dumps({"kind": "mark", "room": room,
                                             "message_id": local["telegram_message_id"]}).encode("utf-8"))
            current["local"]["mark"] = "done"
            link.save_message(queue, current)
        finally:
            queue_store.release_owner_lock(guard, remove=False)


def _expecting(args: argparse.Namespace, sender_name: Optional[str]) -> Optional[dict[str, float]]:
    """``--expect-reply``: how long to wait for an answer before the sender is reminded, once."""
    after = getattr(args, "expect_reply", None)
    if after is None:
        return None
    if sender_name is None:
        raise rules.Refused("invalid_record", "--expect-reply reminds the sending session, and a shell has none to "
                                              "remind; nothing was sent. Send it from a named session.")
    return {"after": float(after)}


def _remind(queue: Path, now: float) -> None:
    """Tower hook: tell a sender, once, that a message it expected an answer to has had none in time.

    Checked on the sender's machine only, for messages here, on a paired machine or behind a bridge alike:
    any answer, ``reins reply`` from wherever it was read, arrives here on the same thread, addressed to the
    sender. Any later message there to the sender counts, read or not. A person in a chat rarely uses the
    app's reply, so anything they write to the sender through that bridge afterwards counts as well.
    """
    messages = link.all_messages(queue)
    answered: dict[tuple[object, object], float] = {}
    for message in messages:
        local = message.get("local") or {}
        at = local.get("admitted_at")
        if isinstance(at, (int, float)):
            for key in ((message.get("thread"), local.get("name")), (f"bridge:{local.get('bridge')}", local.get("name"))):
                answered[key] = max(answered.get(key, 0.0), float(at))
    due = []
    for record, place in [(item, "local") for item in messages] + [(item, "sent") for item in link.all_sent(queue)]:
        try:
            remind = (record.get(place) or {}).get("remind")
            if not isinstance(remind, dict) or remind.get("done") or now < float(remind["at"]):
                continue
            sender = record["from"].get("name")
            last = answered.get((record.get("thread"), sender), 0.0)
            if place == "sent" and record["sent"].get("bridge"):
                last = max(last, answered.get((f"bridge:{record['sent']['bridge']}", sender), 0.0))
            if last <= float(remind["since"]):
                due.append((str(record["id"]), place))
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            print(f"reins: warning: could not check the reply wait of {record.get('id')}: {exc}", file=sys.stderr)
    for message_id, place in due:
        try:
            guard = link.lock(queue)
            try:  # marked before it is sent: a reminder may be lost to a crash, never repeated
                record = link.load_message(queue, message_id) if place == "local" else link.load_sent(queue, message_id)
                if record is None or record[place]["remind"].get("done"):
                    continue
                record[place]["remind"]["done"] = now
                (link.save_message if place == "local" else link.save_sent)(queue, record)
            finally:
                queue_store.release_owner_lock(guard, remove=False)
            row = summary(queue, record)
            waited = rules.wait_text(float(record[place]["remind"]["after"]))
            subject = f"No reply from @{row['to']} yet"
            body = (f"Your message {message_id} to @{row['to']} (\"{row['subject']}\") has had no reply for {waited}. "
                    f"It is {row['state']} there; `reins message show {message_id}` has the details. Decide what "
                    f"comes next: ask again with `reins send {row['to']}`, carry on without it, or tell your user. "
                    "Reins reminds you once.")
            send(queue, argparse.Namespace(reins_notice=True), str(record["from"]["name"]), subject=subject,
                 body=body, refs=[])
        except (KeyError, TypeError, OSError, rules.Refused) as exc:
            print(f"reins: warning: could not remind the sender of {message_id}: {exc}", file=sys.stderr)


def _prune_attachments(queue: Path, now: float, keep: float) -> None:
    """Files a bridge received or sent are kept as long as their message is, then removed."""
    for bridge_dir in (layout.link_root(queue) / "attachments").glob("*"):
        for folder in bridge_dir.glob("*"):
            try:
                if folder.is_dir() and now - folder.stat().st_mtime >= keep:
                    shutil.rmtree(folder, ignore_errors=True)
            except OSError:
                continue


def _has_callback(queue: Path, callback: str) -> bool:
    return layout.ack_path(queue, callback).exists() or any(
        layout.request_path(queue, name, callback).exists()
        for name in (layout.ACTIVE_STATE, "pending", "running", "done", "failed", "canceled"))
