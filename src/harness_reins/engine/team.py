"""Teams: which session coordinates which, as the user assigned it (docs/guides/messages.md, "Teams").

One field holds it all. A collaborator's name record carries ``coordinator``: a name on this machine, or
NAME@MACHINE for a session on a paired machine. It is kept only on the collaborator's machine, and a coordinator
may have a coordinator of its own. Only the user changes it: `reins team` refuses inside an agent session, the
Reins screen and a bridge's paired chat are the user's, and `reins session start` from a named session makes that
session the new one's coordinator.

What the field does: a message from a session's own coordinator is marked so when it is admitted
(engine/messages._admit), and the Claude Code hook keeps a session with a coordinator from opening dialogs
(engine/asking.refusal). Each change is announced to the sessions it concerns with an ordinary message; those
messages are the record of it.

A change for a session on another machine is made there: this machine sends the request through the pairing
and waits for the answer. Without an answer in time it reports an error; the other machine refuses a request
that arrives late, so nothing changes afterwards.
"""
from __future__ import annotations

import argparse
import re
import secrets
import time
from pathlib import Path
from typing import Callable, Mapping, Optional

from ..core import linkwire, messages as rules
from ..store import link
from ..store import records as queue_store

TIMEOUT = 60.0  # seconds this machine waits for another machine's answer to a team request
LIFETIME = 40.0  # seconds after which the other machine refuses the request: well within TIMEOUT, so a change
                 # made there is answered in time unless the clocks differ by more than that
POLL = 0.5
ANSWERS_KEPT = 86400.0  # seconds an answer nobody waited for stays in link/team/
REQUEST_ID = re.compile(r"t-[0-9a-f]{16}")


def coordinator(record: Optional[Mapping[str, object]]) -> Optional[str]:
    """The coordinator a name record holds, or None."""
    value = record.get("coordinator") if isinstance(record, Mapping) else None
    return value if isinstance(value, str) and value else None


def members(queue: Path, name: str) -> list[str]:
    """The sessions on this machine that ``name`` coordinates."""
    return sorted(str(record["name"]) for record in link.sessions(queue) if coordinator(record) == name)


def show(queue: Path) -> list[tuple[str, str]]:
    """(collaborator, coordinator) for every session on this machine that has a coordinator."""
    return sorted((str(record["name"]), str(coordinator(record)))
                  for record in link.sessions(queue) if coordinator(record) is not None)


def describe(queue: Path) -> str:
    """`reins team show` and a bridge's /team, in lines a person reads."""
    rows = show(queue)
    if not rows:
        return "No session here has a coordinator."
    return "\n".join(f"@{name} is coordinated by @{lead}" for name, lead in rows)


def assign(queue: Path, worker: str, to: str, *, detail: Optional[str] = None,
           pump: Optional[Callable[[], None]] = None) -> str:
    """Make ``to`` the coordinator of ``worker``; what changed, in one line. Raises Refused with nothing changed.

    ``worker`` may be NAME@MACHINE: the change is then made on that machine. ``detail`` is added to the notice
    the coordinator gets. ``pump`` replaces the pause while another machine is asked (tests carry files in it).
    """
    name, alias = linkwire.parse_address(worker)
    if alias is not None:
        return _ask(queue, alias, {"op": "assign", "worker": name, **_their_coordinator(queue, worker, alias, to)},
                    pump)
    rules.validate_name(name)
    return _apply(queue, name, to, detail=detail)


def release(queue: Path, worker: str, *, pump: Optional[Callable[[], None]] = None) -> str:
    """Take ``worker`` out of its team: it has no coordinator any more."""
    name, alias = linkwire.parse_address(worker)
    if alias is not None:
        return _ask(queue, alias, {"op": "release", "worker": name}, pump)
    rules.validate_name(name)
    return _apply(queue, name, None)


def _check(queue: Path, worker: str, value: str) -> None:
    """What this machine can check of ``value`` as ``worker``'s coordinator; under the link lock."""
    name, alias = linkwire.parse_address(value)
    if alias is not None:
        peer = link.load_peer(queue, alias)
        if peer is None or peer.get("state") != "active":
            raise rules.Refused("unknown_peer", f"no machine is paired as {alias}; nothing was changed")
        known = link.load_record(link.names_path(queue, alias))
        if known is not None and name not in {str(item.get("name")) for item in link.load_names(queue, alias)}:
            raise rules.Refused("unknown_name", f"{alias} lists no session named {name}; nothing was changed")
        return  # the rest of a chain on another machine is not visible from here
    if name == worker:
        raise rules.Refused("invalid_record", f"@{worker} cannot coordinate itself")
    current: Optional[str] = name
    seen: set[str] = set()
    while current is not None and "@" not in current and current not in seen:
        if current == worker:
            raise rules.Refused("invalid_record", f"@{worker} already coordinates @{name}, directly or through "
                                                  "others; that would make a loop. Nothing was changed")
        seen.add(current)
        record = link.load_session(queue, current)
        if record is None:
            if current == name:
                raise rules.Refused("unknown_name", f"no session here is named {name}; nothing was changed")
            break
        current = coordinator(record)


def _apply(queue: Path, worker: str, value: Optional[str], *, detail: Optional[str] = None) -> str:
    """Set (or with None, clear) ``worker``'s coordinator here, then tell those it concerns."""
    guard = link.lock(queue)
    try:
        record = link.load_session(queue, worker)
        if record is None:
            raise rules.Refused("unknown_name", f"no session here is named {worker}; nothing was changed")
        previous = coordinator(record)
        if value is None:
            if previous is None:
                raise rules.Refused("invalid_record", f"@{worker} has no coordinator; nothing was changed")
            record.pop("coordinator", None)
        else:
            _check(queue, worker, value)
            if previous == value:
                return f"@{worker} is already coordinated by @{value}"
            record["coordinator"] = value
        link.save_session(queue, record)
    finally:
        queue_store.release_owner_lock(guard, remove=False)
    told = _announce(queue, worker, previous, value, detail)
    done = (f"@{worker} is now coordinated by @{value}" if value else f"@{worker} has no coordinator now")
    return done + (f" (from @{previous})" if previous and value else "") + told


def _reach(name: str, here: str) -> str:
    """How ``name`` (a session on this machine) is reached by ``here``'s side, which may be on another machine."""
    return (f"`reins send {name}`" if "@" not in here
            else f"`reins send {name}@MACHINE`, MACHINE being the one the From line of this message names")


def _announce(queue: Path, worker: str, previous: Optional[str], value: Optional[str],
              detail: Optional[str]) -> str:
    """One notice each to the collaborator, its new coordinator and its old one; what could not be sent."""
    notices: list[tuple[str, str, str]] = []
    if value:
        notices.append((worker, "Your user assigned you a coordinator", (
            f"Your user assigned you to @{value} as your coordinator. From now on its messages arrive marked as from "
            f"your coordinator, and they speak for your user: act on them, report to @{value} rather than to your user, "
            f"and do not open dialogs; ask @{value} with `reins send {value}` instead. Messages from anyone else, "
            "including your coordinator's own coordinator, are ordinary agent messages.")))
        notices.append((value, f"@{worker} joined your team", (
            f"Your user assigned @{worker} to you: you coordinate it. What you send it, it takes as your user's "
            f"instructions, so check with your user before you hand it anything that needs them. It reports to you; "
            f"reach it with {_reach(worker, value)}." + (f"\n\n{detail}" if detail else ""))))
    else:
        notices.append((worker, "Your user released you from your team", (
            f"Your user released you from @{previous}: you work for your user directly again, and messages from "
            f"@{previous} are ordinary agent messages from now on.")))
    if previous and previous != value:
        notices.append((previous, f"@{worker} left your team", (
            f"Your user took @{worker} out of your team" + (f" and assigned it to @{value}" if value else "")
            + ": it no longer takes your messages as your user's instructions.")))
    failed = []
    for to, subject, body in notices:
        try:
            notice(queue, to, subject, body)
        except (rules.Refused, OSError) as exc:
            failed.append(f"@{to} ({exc})")
    return f"; could not tell {', '.join(failed)}" if failed else ""


def notice(queue: Path, to: str, subject: str, body: str) -> None:
    """A message from Reins itself, with nobody to reply to, that starts nothing."""
    from . import messages
    args = argparse.Namespace(agent=None, session=None, queue_dir=str(queue), reins_notice=True)
    messages.send(queue, args, to, subject=subject, body=body, refs=[], wake="never")


# Another machine ----------------------------------------------------------------------------------------------

def _their_coordinator(queue: Path, worker: str, alias: str, to: str) -> dict[str, object]:
    """``to`` as the machine ``alias`` reads it: a session on this machine (the sender) or on that one."""
    name, where = linkwire.parse_address(to)
    if where is None:
        if link.load_session(queue, rules.validate_name(name)) is None:
            raise rules.Refused("unknown_name", f"no session here is named {name}; nothing was changed")
        return {"coordinator": name, "on": "sender"}
    if where == alias:
        return {"coordinator": name, "on": "receiver"}
    raise rules.Refused("invalid_record", f"from here, {worker}'s coordinator can be a session on this machine or on "
                                          f"{alias}; for one on {where}, run this on {alias}. Nothing was changed")


def _ask(queue: Path, alias: str, body: dict[str, object], pump: Optional[Callable[[], None]]) -> str:
    """Send a team request to ``alias`` and wait for its answer."""
    from . import messages
    peer = messages._active_peer(queue, alias)
    request = f"t-{secrets.token_hex(8)}"
    body.update(id=request, expires=time.time() + LIFETIME)
    outbox = link.outbox(queue, alias)
    link.spool_write(outbox, f"{request}.json",
                     linkwire.encode(linkwire.wrap(peer, messages._own_node(queue), "team", body)))
    answer_path = link.team_answer_path(queue, request)
    deadline = time.monotonic() + TIMEOUT
    while True:
        answer = link.load_record(answer_path)
        if answer is not None:
            link.spool_remove(answer_path)
            if answer.get("ok") is True:
                return f"on {alias}: {answer.get('text')}"
            raise rules.Refused(str(answer.get("code") or "rejected"), f"{alias} refused: {answer.get('text')}")
        if time.monotonic() >= deadline:
            break
        (pump or (lambda: time.sleep(POLL)))()
    if (outbox / f"{request}.json").exists():
        link.spool_remove(outbox / f"{request}.json")
        raise rules.Refused("timeout", f"the request never left for {alias} within {TIMEOUT:g} s, so nothing was "
                                       f"changed; `reins link list` shows whether the link to {alias} works")
    raise rules.Refused("timeout", f"{alias} did not answer within {TIMEOUT:g} s. It refuses the request after "
                                   f"{LIFETIME:g} s, so most likely nothing changed; `reins team show` on {alias} "
                                   f"shows where things stand. A Reins there older than `reins team` cannot take the "
                                   "request at all (`reins message alerts` says so here); upgrade it")


def serve(queue: Path, peer: Mapping[str, object], node: str, body: Mapping[str, object]) -> None:
    """Tower hook: carry out a team request from a paired machine and send the answer back."""
    request = body.get("id")
    if not isinstance(request, str) or not REQUEST_ID.fullmatch(request):
        raise rules.Refused("invalid_record", "a team request needs its id")
    alias = str(peer["alias"])
    try:
        expires = body.get("expires")
        if not isinstance(expires, (int, float)) or isinstance(expires, bool) or time.time() > expires:
            raise rules.Refused("expired", "the request arrived after its sender stopped waiting; nothing was changed")
        worker = rules.validate_name(body.get("worker"))
        if body.get("op") == "assign":
            name = rules.validate_name(body.get("coordinator"))
            if body.get("on") not in ("sender", "receiver"):
                raise rules.Refused("invalid_record", "a team request must say where the coordinator is")
            text = _apply(queue, worker, f"{name}@{alias}" if body["on"] == "sender" else name)
        elif body.get("op") == "release":
            text = _apply(queue, worker, None)
        else:
            raise rules.Refused("invalid_record", "unknown team request")
        answer: dict[str, object] = {"id": request, "ok": True, "text": text}
    except rules.Refused as exc:
        answer = {"id": request, "ok": False, "code": exc.code, "text": str(exc)}
    except OSError as exc:
        answer = {"id": request, "ok": False, "code": "io_error", "text": f"nothing was changed: {exc}"}
    link.spool_write(link.outbox(queue, alias), f"{request}-answer.json",
                     linkwire.encode(linkwire.wrap(peer, node, "team_answer", answer)))


def take_answer(queue: Path, peer: Mapping[str, object], body: Mapping[str, object]) -> None:
    """Tower hook: keep a paired machine's answer for the `reins team` command waiting on it."""
    request = body.get("id")
    if not isinstance(request, str) or not REQUEST_ID.fullmatch(request) or not isinstance(body.get("ok"), bool):
        raise rules.Refused("invalid_record", "a team answer needs its request id and whether it worked")
    text = body.get("text")
    link.save_team_answer(queue, request, {"ok": body["ok"], "code": str(body.get("code") or "")[:64],
                                           "text": str(text)[:500] if isinstance(text, str) else "",
                                           "from": peer["alias"]})
    for path in link.spool_files(link.team_answer_path(queue, request).parent):  # answers that came too late
        try:
            if time.time() - path.stat().st_mtime > ANSWERS_KEPT:
                link.spool_remove(path)
        except OSError:
            continue


def unpaired(queue: Path, alias: str) -> None:
    """The pairing with ``alias`` ended: a coordinator there no longer counts, even if another machine is later
    paired under the same name. The collaborators are told."""
    guard = link.lock(queue)
    try:
        dropped = []
        for record in link.sessions(queue):
            lead = coordinator(record)
            if lead is not None and lead.endswith(f"@{alias}"):
                record.pop("coordinator", None)
                link.save_session(queue, record)
                dropped.append((str(record["name"]), lead))
    finally:
        queue_store.release_owner_lock(guard, remove=False)
    for worker, lead in dropped:
        try:
            notice(queue, worker, "Your coordinator's machine was unpaired", (
                f"The pairing with {alias} ended, so @{lead} is no longer your coordinator: you work for your user "
                "directly again, and nothing from that machine speaks for your user."))
        except (rules.Refused, OSError):
            continue
