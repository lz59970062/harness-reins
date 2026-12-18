"""Approvals without dialogs: a Claude Code session that works with Reins never waits on a permission prompt.

Claude Code's PermissionRequest hook runs `reins _claude-hook --permission` when a call would open one. For a
session registered with Reins the hook answers at once, so no dialog ever holds the turn open:

- allow, when the person has approved exactly this call: they answered "允许 CODE" (or "allow CODE") in a chat
  app bridge, which Reins checked came from the paired person, or typed just that in the session's own window;
- deny otherwise, telling the agent to ask the person in words with the call's CODE, end its turn, and make the
  same call again once they said yes.

CODE comes from the call itself (tool and input), so a yes counts for that call only, once, within GRANT_SECONDS.
A session not registered with Reins is left alone: its dialog opens as usual.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from pathlib import Path
from typing import Mapping, Optional

from ..core import messages as rules
from ..store import layout, link
from ..store import records as queue_store
from . import team

DIRECTORY = "approvals"
GRANT_SECONDS = 3600.0   # how long a yes waits for its call
SCAN_LIMIT = 1 << 20     # bytes of the transcript's end read for a yes typed in the window
_LETTERS = "abcdefghjkmnpqrstuvwxyz"  # no i, l, o: a code is read off a phone
# A yes starts its line: "不要允许 abcdef" or "don't allow abcdef" is none.
_YES = re.compile(r"^[ \t]*(?:允许|同意|批准|allow|approve)[ \t]*[:：]?[ \t]*([a-z]{6})\b", re.IGNORECASE | re.MULTILINE)
_ONLY_YES = re.compile(r"\s*(?:允许|同意|批准|allow|approve)\s*[:：]?\s*([a-z]{6})[\s.!。！]*", re.IGNORECASE)
_SESSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def code(tool_name: object, tool_input: object) -> str:
    """Six letters naming one call: the same tool with the same input gets the same code."""
    digest = hashlib.sha256(json.dumps([tool_name, tool_input], sort_keys=True, ensure_ascii=False,
                                       default=str).encode("utf-8")).digest()
    return "".join(_LETTERS[byte % len(_LETTERS)] for byte in digest[:6])


def codes_in(text: str) -> list[str]:
    """The codes a message approves: each "允许 CODE" / "allow CODE" in it."""
    return [match.lower() for match in _YES.findall(text or "")]


def _path(queue: Path, session: str, value: str) -> Path:
    return queue / DIRECTORY / session / f"{value}.json"


def grant(queue: Path, session: str, value: str, by: str) -> None:
    """Record the person's yes to the call ``value`` of the Reins session ``session``."""
    if not _SESSION.match(session) or not re.fullmatch(r"[a-z]{6}", value):
        return
    path = _path(queue, session, value)
    queue_store.private_directory(path.parent)
    queue_store.write_private_text(path, json.dumps({"at": time.time(), "by": by}))


def take(queue: Path, session: str, value: str, now: Optional[float] = None) -> bool:
    """Use up a yes to the call ``value``: True once, while it is fresh."""
    path = _path(queue, session, value)
    try:
        at = float(json.loads(path.read_text(encoding="utf-8")).get("at"))
    except (OSError, ValueError, TypeError, AttributeError):
        return False
    try:
        path.unlink()
    except OSError:
        return False
    return 0 <= (time.time() if now is None else now) - at <= GRANT_SECONDS


def typed(queue: Path, session: str, transcript: object, value: str) -> bool:
    """Whether the person typed a yes to ``value`` in the window, once: a message of their own in the transcript
    that says nothing but "允许 CODE". Never a tool's output, a hook's text, a note the harness added, or a message
    Reins delivered (whose text carries other words around anything an agent put in it). Each such message counts
    for one call: it is remembered as used."""
    used_path = queue / DIRECTORY / session / "used.json"
    try:
        used = set(json.loads(used_path.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        used = set()
    try:
        with open(str(transcript), "rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - SCAN_LIMIT))
            tail = handle.read().decode("utf-8", "replace")
    except (OSError, TypeError):
        return False
    for line in tail.splitlines():
        if value not in line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("type") != "user" or entry.get("isMeta"):
            continue
        key = str(entry.get("uuid") or "")
        content = (entry.get("message") or {}).get("content")
        texts = [content] if isinstance(content, str) else [
            item.get("text") for item in content or [] if isinstance(item, dict) and item.get("type") == "text"]
        if not key or key in used or len(texts) != 1 or not isinstance(texts[0], str):
            continue
        match = _ONLY_YES.fullmatch(texts[0])
        if match and match.group(1).lower() == value:
            used.add(key)
            queue_store.private_directory(used_path.parent)
            queue_store.write_private_text(used_path, json.dumps(sorted(used)[-500:]))
            return True
    return False


def _name(queue: Path, session: str) -> Optional[dict]:
    """The Reins record of a Claude Code session, when it is registered."""
    return next((record for record in link.sessions(queue)
                 if record.get("harness") == "claude" and record.get("session") == session), None)


def _how_to_ask(queue: Path, record: Mapping[str, object]) -> str:
    name = str(record.get("name"))
    for bridge in link.bridges(queue):
        if bridge.get("chat") is not None and bridge.get("to") == name:
            return f"with `reins send {bridge.get('as') or 'me'}@{bridge.get('name')}`, where your user reads you"
    lead = team.coordinator(record)
    if lead is not None:
        return (f"through @{lead}, your coordinator, with `reins send {lead}`: it asks your user, who answers in "
                "their chat app or this window")
    return "in your reply here; they answer in this window or in their chat app"


def _answer(behavior: str, message: Optional[str] = None) -> None:
    decision: dict[str, object] = {"behavior": behavior}
    if message:
        decision["message"] = message
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": decision}},
                     ensure_ascii=False))


def hook(args: argparse.Namespace) -> int:
    """Hidden `reins _claude-hook --permission`, synchronous on PermissionRequest. Never fails the call on its own
    trouble: then it says nothing and Claude Code decides as it would without it."""
    try:
        hook_input = json.load(sys.stdin)
    except ValueError:
        return 0
    if not isinstance(hook_input, Mapping) or not isinstance(hook_input.get("session_id"), str):
        return 0
    try:
        queue = layout.queue_dir(args).expanduser().absolute()
        record = _name(queue, hook_input["session_id"])
        if record is None:
            return 0  # not a Reins session: its dialog opens as usual
        value = code(hook_input.get("tool_name"), hook_input.get("tool_input"))
        name = str(record.get("name") or "")
        if not _SESSION.match(name):
            return 0
        if take(queue, name, value) or typed(queue, name, hook_input.get("transcript_path"), value):
            _answer("allow")
            return 0
        how = _how_to_ask(queue, record)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, rules.Refused):
        return 0
    _answer("deny", f"Reins keeps this session free of permission dialogs, so this call was not shown to your user "
                    f"and needs their approval. Ask them in words {how}: what you want to run, why, and the code "
                    f"{value}. Then end your turn. Once they answer \"允许 {value}\" (or \"allow {value}\"), make exactly "
                    "the same call again and it goes through. A changed call has another code and needs its own yes.")
    return 0
