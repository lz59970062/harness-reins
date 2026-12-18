"""A Claude Code session waiting on a dialog: a permission prompt, a question, anything else.

While a dialog is up the turn does not end, and the Reins hook only hands
things over when a turn ends: job results, messages from other sessions and the
user's own Telegram messages all wait behind it. With no pane showing the
session (closed with Alt+x in the TUI, say) nobody sees why. Claude Code writes
that it waits into its session record; that is what is read here. Senders are
told, and the Telegram bridge bound to the session is told once per dialog.

For a choice dialog (AskUserQuestion) a PreToolUse hook also records the
question, so the bridge gets the question and its options. Whether that
question is still open is read from the session's transcript (the answer, or a
cancel, is written there as the tool's result), so nothing has to clear it.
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
from . import team

DIRECTORY = "asking"
TELL_AFTER = 60.0        # seconds a dialog stays up before the bridge is told: someone at the terminal answers sooner
LOOK_EVERY = 10.0        # seconds between the tower's looks; each one reads every bound session's record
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
                "questions": _questions(hook_input.get("tool_input"))}
        _write(_path(queue, session), data)
    except OSError:
        pass


DIALOG_TOOLS = ("AskUserQuestion", "EnterPlanMode")  # tools whose dialog holds the turn open until a person answers


def refusal(queue: Path, session: str) -> Optional[str]:
    """Why this session must not open a dialog and whom to ask instead, or None when a person may answer one.

    A session your user assigned a coordinator works for it, unattended, so it asks the coordinator. A session your
    user talks to through a chat app bridge asks in plain text, which reaches the chat. Either way a dialog would
    hold the turn open, and everything Reins brings the session would wait behind it. Any other session registered
    with Reins asks in plain words too: the person wants none of them waiting on a dialog. Only a session Reins
    does not know may open one.
    """
    names = [record for record in link.sessions(queue)
             if record.get("harness") == "claude" and record.get("session") == session]
    for record in names:
        lead = team.coordinator(record)
        if lead is not None:
            return (f"your user assigned you to @{lead}, your coordinator, and nobody watches your window. Ask @{lead} "
                    f"with `reins send {lead}` instead")
    reached = {str(record.get("name")) for record in names}
    for bridge in link.bridges(queue):
        if bridge.get("chat") is not None and str(bridge.get("to")) in reached:
            return (f"your user talks to you through {str(bridge.get('kind') or 'a chat app').capitalize()} (bridge "
                    f"{bridge.get('name')}), where a dialog cannot be answered. Ask your user there instead, with "
                    f"`reins send {bridge.get('as') or 'me'}@{bridge.get('name')}` (or `reins reply` to their message)")
    if names:
        return ("your user has the sessions that work with Reins run without dialogs. Ask in plain words in your "
                "reply instead, and they answer in this window or in their chat app")
    return None


def _deny(reason: str) -> None:
    text = (f"Do not open a dialog here: {reason}, then end your turn. A dialog would hold this turn open until "
            "someone answers it at the terminal, and messages and job results could not get in meanwhile.")
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                             "permissionDecisionReason": text}}))


def hook(args: argparse.Namespace) -> int:
    """Hidden `reins _claude-hook --asking`, synchronous on PreToolUse of a dialog tool.

    Refuses the dialog where nobody could answer it (see ``refusal``); otherwise notes a question and gets out
    of the way. Never fails the tool call on its own trouble.
    """
    try:
        hook_input = json.load(sys.stdin)
    except ValueError:
        return 0
    if not isinstance(hook_input, Mapping):
        return 0
    session = hook_input.get("session_id")
    try:
        queue = layout.queue_dir(args).expanduser().absolute()
        reason = refusal(queue, session) if isinstance(session, str) else None
    except (OSError, ValueError, RuntimeError, rules.Refused):
        return 0
    if reason and hook_input.get("tool_name") in DIALOG_TOOLS:
        _deny(reason)
        return 0
    record(queue, hook_input)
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
    # Only an answer or a closed window ends a question: its record is written before Claude Code says it waits.
    from ..harness.claude import session as claude_session
    return not _answered(data) and claude_session.open_window(str(data["session"]), os.environ) is not None


def waiting(queue: Path, session: str) -> Optional[dict[str, object]]:
    """The question this session's open window asked and nobody answered yet, or None. One that is over is removed."""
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


def _claude_session(queue: Path, name: str) -> Optional[str]:
    target = link.load_session(queue, name)
    if not target or target.get("harness") != "claude" or not isinstance(target.get("session"), str):
        return None
    return str(target["session"])


def note(queue: Path, name: str) -> Optional[str]:
    """What a sender is told when the Claude Code session called ``name`` waits on a dialog."""
    from ..harness.claude import session as claude_session
    session = _claude_session(queue, name)
    held = claude_session.waiting_for(session, os.environ) if session else None
    if held is None:
        return None
    data = waiting(queue, str(session))
    what = f"question {first_question(data)!r}" if data else held.what
    return (f"{name} is waiting for an answer in its window ({what}); this message reaches it once someone "
            "answers there")


def _text(name: str, what: str, data: Optional[Mapping[str, object]]) -> str:
    lines = [f"{name} is waiting for an answer in its window ({what}). Until it is answered at the terminal, your "
             "messages and its job results wait behind it.", ""]
    for item in (data or {}).get("questions") or []:
        lines.append(str(item["question"]))
        lines += [f"- {option}" for option in item.get("options") or []]
        lines.append("")
    return "\n".join(lines).strip()


_looked = 0.0


def step(queue: Path, now: Optional[float] = None) -> None:
    """Tower hook: tell each bridge whose session has waited a while on a dialog, once per dialog. Never raises."""
    global _looked
    moment = time.time() if now is None else now
    if now is None:
        if 0 <= moment - _looked < LOOK_EVERY:
            return
        _looked = moment
    from ..harness.claude import session as claude_session
    directory = queue / DIRECTORY
    try:
        for path in directory.glob("*.json"):
            waiting(queue, path.stem)  # drops a question that is over
        bridges = link.bridges(queue)
    except (OSError, ValueError, rules.Refused):
        return
    for bridge in bridges:
        try:
            name = str(bridge.get("to"))
            session = _claude_session(queue, name) if bridge.get("chat") is not None else None
            held = claude_session.waiting_for(session, os.environ) if session else None
            if held is None or held.since is None or moment - held.since < TELL_AFTER:
                continue
            outbox = link.outbox(queue, str(bridge["name"]))  # refuses a bridge name that is not a name
            told = directory / f"{bridge['name']}.told"
            mark = f"{session} {held.since}"
            try:
                if told.read_bytes() == mark.encode("utf-8"):
                    continue
            except OSError:
                pass
            # Marked before it is sent: a marker that cannot be written must not resend it every look.
            queue_store.private_directory(directory)
            told.write_bytes(mark.encode("utf-8"))
            message_id = rules.new_message_id(moment)
            wire = {"id": message_id, "text": _text(name, held.what, waiting(queue, str(session))),
                    "attachments": [], "reply_to": None}
            link.spool_write(outbox, f"{message_id}.json", json.dumps(wire, ensure_ascii=False).encode("utf-8"))
        except (OSError, ValueError, KeyError, TypeError, rules.Refused):
            continue
