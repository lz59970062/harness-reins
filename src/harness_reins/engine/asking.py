"""A Claude Code session waiting on a choice dialog (AskUserQuestion).

While the dialog is open the turn does not end, and the Reins hook only hands
things over when a turn ends: job results, messages from other sessions and the
user's own Telegram messages all wait behind it. A PreToolUse hook on
AskUserQuestion records the question here. Whether it is still open is read
from the session's transcript (the answer, or a cancel, is written there as the
tool's result), so nothing has to clear the record. Senders are told, and the
Telegram bridge bound to that session gets the question once.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Mapping, Optional

from ..core import messages as rules
from ..store import layout
from ..store import link
from ..store import records as queue_store

DIRECTORY = "asking"
TELL_AFTER = 60.0        # seconds a question stays open before the bridge is told: someone at the terminal answers sooner
SCAN_LIMIT = 4 << 20     # bytes written after the question beyond which the session has plainly moved on
_SESSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_TOOL_USE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def _path(queue: Path, session: str) -> Path:
    return queue / DIRECTORY / f"{session}.json"


def _questions(tool_input: object) -> list[dict[str, object]]:
    found = tool_input.get("questions") if isinstance(tool_input, Mapping) else None
    kept = []
    for item in found if isinstance(found, list) else []:
        if not isinstance(item, Mapping) or not isinstance(item.get("question"), str):
            continue
        options = [str(option.get("label"))[:120] for option in item.get("options") or []
                   if isinstance(option, Mapping) and option.get("label")][:8]
        kept.append({"question": item["question"][:500], "options": options, "multi": bool(item.get("multiSelect"))})
    return kept[:4]


def record(queue: Path, hook_input: Mapping[str, object]) -> None:
    """The PreToolUse hook: note the question this session is about to ask. Never raises."""
    session, transcript = hook_input.get("session_id"), hook_input.get("transcript_path")
    tool_use = hook_input.get("tool_use_id")
    if (hook_input.get("tool_name") != "AskUserQuestion" or not isinstance(session, str)
            or not _SESSION.fullmatch(session) or not isinstance(transcript, str)
            or not isinstance(tool_use, str) or not _TOOL_USE.fullmatch(tool_use)):
        return
    try:
        size = os.stat(transcript).st_size
        data = {"session": session, "transcript": transcript, "tool_use_id": tool_use, "size": size,
                "at": time.time(), "questions": _questions(hook_input.get("tool_input")), "told": False}
        _write(_path(queue, session), data)
    except OSError:
        pass


def hook(args: argparse.Namespace) -> int:
    """Hidden `reins _claude-hook --asking`, synchronous on PreToolUse of AskUserQuestion: note it, get out of the way."""
    try:
        hook_input = json.load(sys.stdin)
    except ValueError:
        return 0
    if isinstance(hook_input, Mapping):
        record(layout.queue_dir(args).expanduser().absolute(), hook_input)
    return 0


def _write(path: Path, data: Mapping[str, object]) -> None:
    queue_store.private_directory(path.parent)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def _answered(data: Mapping[str, object]) -> bool:
    """Whether the transcript holds the dialog's result (an answer or a cancel) after the question."""
    try:
        with open(str(data["transcript"]), "rb") as handle:
            handle.seek(int(str(data["size"])))
            written = handle.read(SCAN_LIMIT + 1)
    except (OSError, ValueError, KeyError):
        return True  # no transcript to read: nothing to say it still waits
    if len(written) > SCAN_LIMIT:
        return True
    needle = f'"tool_use_id":"{data["tool_use_id"]}"'.encode()
    for line in written.splitlines():
        if needle not in line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        content = entry.get("message", {}).get("content") if isinstance(entry, dict) else None
        if entry.get("type") == "user" and isinstance(content, list) and any(
                isinstance(item, dict) and item.get("type") == "tool_result"
                and item.get("tool_use_id") == data["tool_use_id"] for item in content):
            return True
    return False


def _open(data: Mapping[str, object]) -> bool:
    from ..harness.claude import session as claude_session
    return not _answered(data) and claude_session.open_window(str(data["session"]), os.environ) is not None


def waiting(queue: Path, session: str) -> Optional[dict[str, object]]:
    """The question this session's open window waits on, or None. A record that is over is removed."""
    if not _SESSION.fullmatch(session):
        return None
    path = _path(queue, session)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(data, dict) and data.get("session") == session and _open(data):
        return data
    try:
        path.unlink()
    except OSError:
        pass
    return None


def first_question(data: Mapping[str, object]) -> str:
    questions = data.get("questions") or []
    return str(questions[0]["question"]) if questions else "a question"


def note(queue: Path, name: str) -> Optional[str]:
    """What a sender is told when the Claude Code session called ``name`` is held by a choice dialog."""
    target = link.load_session(queue, name)
    if not target or target.get("harness") != "claude" or not isinstance(target.get("session"), str):
        return None
    data = waiting(queue, str(target["session"]))
    if data is None:
        return None
    return (f"{name} is waiting for an answer in its window ({first_question(data)!r}); this message reaches it "
            "once someone answers there")


def _text(name: str, data: Mapping[str, object]) -> str:
    lines = [f"{name} is waiting for your answer in its window. Until it is answered at the terminal, your messages "
             "and its job results wait behind it.", ""]
    for item in data.get("questions") or []:
        lines.append(str(item["question"]))
        lines += [f"- {option}" for option in item.get("options") or []]
        lines.append("")
    return "\n".join(lines).strip()


def step(queue: Path, now: Optional[float] = None) -> None:
    """Tower hook: drop what is over, and tell the bridge bound to a session that has waited a while. Never raises."""
    directory = queue / DIRECTORY
    try:
        paths = sorted(directory.glob("*.json"))
    except OSError:
        return
    if not paths:
        return
    moment = time.time() if now is None else now
    for path in paths:
        try:
            data = waiting(queue, path.stem)
            if data is None or data.get("told") or moment - float(str(data.get("at"))) < TELL_AFTER:
                continue
            for bridge in link.bridges(queue):
                target = link.load_session(queue, str(bridge.get("to")))
                if not target or target.get("session") != data["session"] or bridge.get("chat") is None:
                    continue
                message_id = rules.new_message_id(moment)
                wire = {"id": message_id, "text": _text(str(bridge["to"]), data), "attachments": [], "reply_to": None}
                link.spool_write(link.outbox(queue, str(bridge["name"])), f"{message_id}.json",
                                 json.dumps(wire, ensure_ascii=False).encode("utf-8"))
            _write(path, dict(data, told=True))
        except (OSError, ValueError, KeyError, TypeError, rules.Refused):
            continue
