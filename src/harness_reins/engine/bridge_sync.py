"""``_bridge-sync``: one Telegram bot's poller and sender (docs/design/bridges.md, sections 4 to 6).

The tower keeps one per bridge; a lock makes sure there is only one, as for
``_link-sync``. It never admits anything: what the paired chat writes lands in
``link/inbound/<bridge>/`` for the tower, and so does a receipt for each message
it sent. Two threads keep receiving and sending independent.

- receive: getUpdates, write the paired chat's text messages to inbound, then move
  the offset past them. A crash between the two repeats an update; the tower takes
  it once, by its update id.
- send: each outbox file goes out as a rich message (its Markdown rendered; plain
  sendMessage when Telegram refuses that), then a receipt is written and
  the outbox file removed. A crash between the two sends that message twice.
- pairing: until a chat is paired, only a matching `/pair <code>` in a private chat
  is listened to.
"""
from __future__ import annotations

import hashlib
import hmac
import functools
import json
import os
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Mapping, Optional

from ..core import results
from ..core.messages import Refused
from ..runtime import worker_command
from ..store import link
from ..store import records as queue_store
from . import link_sync, telegram

PAIRING_SECONDS = 600
STRANGER_ALERT_SECONDS = 86400
SEND_POLL = 0.5
BACKOFF_FIRST = 2.0
BACKOFF_LIMIT = 300.0
UNSUPPORTED = "Only text, photos and files reach the session for now."
TOO_BIG = "That file is over 20 MB, the most a Telegram bot can receive."
UNSUPPORTED_KINDS = ("voice", "video", "audio", "sticker", "animation", "video_note")


def lock_id(name: str) -> str:
    return f"bridge-{name}"


def pairing_code() -> str:
    return secrets.token_hex(16)


def code_hash(code: str) -> str:
    return hashlib.sha256(code.strip().encode("utf-8")).hexdigest()


def read_token(bridge: Mapping[str, object]) -> str:
    try:
        return Path(str(bridge["token_file"])).expanduser().read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise telegram.TelegramError(None, f"cannot read the token file {bridge['token_file']}: {exc.strerror}") from None


def _alert(queue: Path, name: str, key: str, reason: str) -> None:
    guard = link.lock(queue)
    try:
        link.save_alert(queue, f"bridge:{name}:{key}", {"at": results.timestamp(time.time()), "reason": reason,
                                                        "kind": "link", "thread": None, "from": name,
                                                        "to": "this machine"})
    finally:
        queue_store.release_owner_lock(guard, remove=False)


def _pair(queue: Path, name: str, bot: telegram.Telegram, message: Mapping[str, object]) -> bool:
    """A `/pair <code>` from a private chat while pairing is open: bind that chat. Whether it did."""
    text, chat, sender = message.get("text"), message.get("chat") or {}, message.get("from") or {}
    if not isinstance(text, str) or not text.startswith("/pair ") or chat.get("type") != "private":
        return False
    guard = link.lock(queue)
    try:
        bridge = link.load_bridge(queue, name)
        expected, expires = (bridge or {}).get("pair_hash"), (bridge or {}).get("pair_expires")
        if (bridge is None or bridge.get("chat") is not None or not isinstance(expected, str)
                or not isinstance(expires, (int, float)) or time.time() > expires
                or not hmac.compare_digest(code_hash(text[len("/pair "):]), expected)):
            return False
        bridge = {key: value for key, value in bridge.items() if key not in ("pair_hash", "pair_expires")}
        bridge.update(chat=int(chat["id"]), user=int(sender["id"]), paired_at=results.timestamp(time.time()))
        link.save_bridge(queue, bridge)
    finally:
        queue_store.release_owner_lock(guard, remove=False)
    bot.send(int(chat["id"]), f"Paired: messages here now reach the Reins session {bridge['to']}, and it writes to you "
                              f"as {bridge['as']}@{name}.")
    return True


def receive_once(queue: Path, name: str, bot: telegram.Telegram, offset: Optional[int], wait: int,
                 identity: str) -> Optional[int]:
    """One getUpdates round; the next offset. Writes to inbound before the offset moves.

    ``identity`` is the bot this poller's own token belongs to; every record carries it, so nothing fetched
    through a bot the bridge no longer uses can pass as the new one's.
    """
    updates = bot.poll(offset, wait)
    if not updates:
        return offset
    bridge = link.load_bridge(queue, name) or {}
    if str(bridge.get("bot_id")) != identity:
        return offset  # the bridge moved to another bot: leave it all to the poller that is started for that
    for update in updates:
        message = update.get("message")
        if not isinstance(message, dict) or not isinstance(update.get("update_id"), int):
            continue
        chat, sender = message.get("chat") or {}, message.get("from") or {}
        if bridge.get("chat") is None:
            if _pair(queue, name, bot, message):
                bridge = link.load_bridge(queue, name) or {}
            continue  # nothing but a pairing is listened to before one exists
        if chat.get("id") != bridge.get("chat") or sender.get("id") != bridge.get("user") or chat.get("type") != "private":
            _stranger(queue, name, chat)
            continue
        text = message.get("text") if isinstance(message.get("text"), str) else message.get("caption")
        if isinstance(text, str) and text.startswith("/pair"):
            continue  # the pairing itself, read again, or a second one: never a message for the session
        own_id = message.get("message_id") if isinstance(message.get("message_id"), int) else None
        if isinstance(message.get("text"), str) and _team_command(queue, bot, message["text"], int(chat["id"]), own_id):
            continue  # the paired person's own team command: done here, never passed to a session
        attachments = _fetch(queue, name, bot, identity, update["update_id"], message, int(chat["id"]), own_id)
        if attachments is None:
            continue  # answered already: too big, or a kind not passed on
        if not attachments and (not isinstance(text, str) or not text.strip()):
            bot.send(int(chat["id"]), UNSUPPORTED, own_id)
            continue
        reply = message.get("reply_to_message")
        record = {"kind": "message", "bot": identity, "update_id": update["update_id"], "message_id": own_id,
                  "text": text if isinstance(text, str) else "", "attachments": attachments,
                  "reply_to": reply.get("message_id") if isinstance(reply, dict) else None,
                  "date": message.get("date")}
        link.spool_write(link.inbound(queue, name), f"u-{update['update_id']}.json",
                         json.dumps(record, ensure_ascii=False).encode("utf-8"))
    last = max(int(update["update_id"]) for update in updates if isinstance(update.get("update_id"), int))
    link.save_offset(queue, name, last + 1, identity)  # tagged: a late write by an old poller is ignored
    return last + 1


TEAM_USAGE = "Use /assign NAME COORDINATOR, /release NAME or /team (names here, or NAME@MACHINE)."


def _team_command(queue: Path, bot: telegram.Telegram, text: str, chat: int, own_id: Optional[int]) -> bool:
    """/assign, /release and /team from the paired person (only they get this far): carried out by Reins and
    answered in the chat, so a session never sees them and cannot pass for them. Whether ``text`` was one."""
    words = text.split()
    command = words[0].split("@", 1)[0] if words else ""
    if command not in ("/assign", "/release", "/team"):
        return False
    from . import team
    names = [word.lstrip("@") for word in words[1:]]
    try:
        if command == "/team" and not names:
            answer = team.describe(queue)
        elif command == "/assign" and len(names) == 2:
            answer = "Done: " + team.assign(queue, names[0], names[1])
        elif command == "/release" and len(names) == 1:
            answer = "Done: " + team.release(queue, names[0])
        else:
            answer = TEAM_USAGE
    except (Refused, OSError) as exc:
        answer = f"Not changed: {exc}"
    bot.send(chat, answer, own_id)
    return True


def _safe_name(name: object, fallback: str) -> str:
    """A file name that stays inside its directory and says what it is."""
    text = Path(str(name or "")).name.strip().lstrip(".")
    text = "".join(c if c.isprintable() and c not in '/\\:' else "_" for c in text)
    stem, suffix = os.path.splitext(text)
    if len(suffix.encode("utf-8")) > 16:
        stem, suffix = text, ""
    # A path component holds 255 bytes, and one CJK character takes three: cut by bytes, keep the extension.
    stem = stem.encode("utf-8")[:200 - len(suffix.encode("utf-8"))].decode("utf-8", "ignore")
    return (stem + suffix) if stem else fallback


def _fetch(queue: Path, name: str, bot: telegram.Telegram, identity: str, update: int, message: Mapping[str, object],
           chat: int, own_id: Optional[int]) -> Optional[list[dict[str, object]]]:
    """Download what came with a message into the bridge's attachments; None when it was answered instead."""
    wanted = []
    photos = message.get("photo")
    if isinstance(photos, list) and photos and isinstance(photos[-1], dict):
        wanted.append(("photo", photos[-1], "photo.jpg"))  # the largest size comes last
    document = message.get("document")
    if isinstance(document, dict):
        wanted.append(("document", document, _safe_name(document.get("file_name"), "file")))
    if not wanted and any(kind in message for kind in UNSUPPORTED_KINDS):
        bot.send(chat, UNSUPPORTED, own_id)
        return None
    found = []
    for kind, item, filename in wanted:
        if int(item.get("file_size") or 0) > telegram.DOWNLOAD_LIMIT:
            bot.send(chat, TOO_BIG, own_id)
            return None
        target = link.attachments_dir(queue, name) / f"in-{identity}-{update}" / filename
        try:
            size = target.stat().st_size if target.is_file() else bot.download(str(item["file_id"]), target)
        except telegram.TelegramError as exc:
            if not exc.permanent:
                raise  # the whole round again; the offset has not moved
            bot.send(chat, TOO_BIG if "too big" in str(exc) else f"That file could not be fetched: {exc}", own_id)
            return None
        found.append({"kind": kind, "name": filename, "size": size, "path": str(target)})
    return found


def _stranger(queue: Path, name: str, chat: Mapping[str, object]) -> None:
    """Someone other than the paired chat: drop it, answer nothing, and tell a person at most once a day."""
    key = f"stranger-{chat.get('id')}"
    for alert in link.alerts(queue):
        if alert.get("key") == key and isinstance(alert.get("epoch"), (int, float)) \
                and time.time() - alert["epoch"] < STRANGER_ALERT_SECONDS:
            return
    guard = link.lock(queue)
    try:
        link.save_alert(queue, f"bridge:{name}:{key}", {
            "at": results.timestamp(time.time()), "epoch": time.time(), "key": key, "kind": "link", "thread": None,
            "from": name, "to": "this machine",
            "reason": f"a chat other than the paired one wrote to the {name} bot; it was dropped and not answered"})
    finally:
        queue_store.release_owner_lock(guard, remove=False)


def _upload(bot: telegram.Telegram, chat: int, path: Path, caption: str, reply_to: Optional[int]) -> list[int]:
    if not path.is_file():
        raise telegram.TelegramError(400, f"Telegram 400: the attachment {path.name} is gone")
    return [bot.upload(chat, path, caption, reply_to)]


def _deliver(bot: telegram.Telegram, chat: int, text: str, reply_to: Optional[int], files: list[Path],
             progress: Mapping[str, object], save: Callable[[dict[str, object]], None]) -> list[int]:
    """Text, files or both; the Telegram message ids in order. A short text rides as the first file's caption.

    ``progress`` is what an earlier try already sent and ``save`` records each part once it went, so a try
    that fails halfway is followed by one that sends only the rest.
    """
    parts: list[Callable[[], list[int]]] = []
    caption = text
    if not files or len(text) > telegram.CAPTION_LIMIT:
        parts.append(functools.partial(bot.send_markdown, chat, text, reply_to))
        caption, reply_to = "", None
    for number, path in enumerate(files):
        parts.append(functools.partial(_upload, bot, chat, path, caption if number == 0 else "",
                                       reply_to if number == 0 else None))
    done = int(progress.get("parts") or 0)
    ids = [int(item) for item in progress.get("ids") or []]
    for part in parts[done:]:
        ids += part()
        done += 1
        save({"parts": done, "ids": ids})
    return ids


def send_once(queue: Path, name: str, bot: telegram.Telegram, identity: str) -> int:
    """Send what waits in the outbox; how many went. A refusal for good becomes a failed receipt."""
    bridge = link.load_bridge(queue, name) or {}
    if bridge.get("chat") is None or str(bridge.get("bot_id")) != identity:
        return 0
    count = 0
    for path in link.spool_files(link.outbox(queue, name), 20):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            link.spool_remove(path)
            continue
        receipt: dict[str, object] = {"kind": "receipt", "bot": identity, "id": record.get("id"),
                                      "at": time.time()}
        def save(progress: dict[str, object], path: Path = path, record: dict = record) -> None:
            link.spool_write(path.parent, path.name,
                             json.dumps(dict(record, progress=progress), ensure_ascii=False).encode("utf-8"))

        try:
            ids = _deliver(bot, int(bridge["chat"]), str(record.get("text") or ""), record.get("reply_to"),
                           [Path(str(item)) for item in record.get("attachments") or []],
                           record.get("progress") or {}, save)
            receipt.update(state="published", telegram_ids=ids)
        except telegram.TelegramError as exc:
            if not exc.permanent:
                raise
            receipt.update(state="failed", code=f"telegram_{exc.status}", reason=str(exc))
        link.spool_write(link.inbound(queue, name), f"r-{record.get('id')}.json",
                         json.dumps(receipt, ensure_ascii=False).encode("utf-8"))
        link.spool_remove(path)
        count += 1
    return count


def _receive_loop(queue: Path, name: str, bot: telegram.Telegram, identity: str, stop: threading.Event,
                  status: link_sync._Status) -> None:
    offset = link.load_offset(queue, name, identity)
    backoff = BACKOFF_FIRST
    while not stop.is_set():
        try:
            offset = receive_once(queue, name, bot, offset, telegram.POLL_TIMEOUT, identity)
            status.ok("receive")
            backoff = BACKOFF_FIRST
        except Exception as exc:  # noqa: BLE001 - a thread that died silently would leave the bridge deaf
            status.error("receive", str(exc))
            stop.wait(backoff)
            backoff = min(backoff * 2, BACKOFF_LIMIT)


def _send_loop(queue: Path, name: str, bot: telegram.Telegram, identity: str, stop: threading.Event,
               status: link_sync._Status) -> None:
    backoff = BACKOFF_FIRST
    while not stop.is_set():
        try:
            if not send_once(queue, name, bot, identity):
                stop.wait(SEND_POLL)
                continue
            status.ok("send")
            backoff = BACKOFF_FIRST
        except Exception as exc:  # noqa: BLE001 - see _receive_loop
            status.error("send", str(exc))
            stop.wait(backoff)
            backoff = min(backoff * 2, BACKOFF_LIMIT)


def run(queue: Path, name: str) -> int:
    """The hidden ``reins _bridge-sync --bridge NAME``. Returns when the bridge is gone or its daemon is."""
    guard = queue_store.acquire_owner_lock(queue, lock_id(name), blocking=False)
    if guard is None:
        return 0
    parent = os.getppid()
    try:
        bridge = link.load_bridge(queue, name)
        if bridge is None:
            return 0
        status = link_sync._Status(queue, name, name, telegram.diagnose)
        try:
            token = read_token(bridge)  # read once: the client and the change check use this same one
            bot = telegram.Telegram(token)
            identity = bot.me()[0]  # which bot this token is, by its permanent id, asked of Telegram
        except telegram.TelegramError as exc:
            status.error("receive", str(exc))
            return 1  # the tower tries again in a while; the status says why
        stop = threading.Event()
        threads = [threading.Thread(target=_receive_loop, args=(queue, name, bot, identity, stop, status), daemon=True),
                   threading.Thread(target=_send_loop, args=(queue, name, bot, identity, stop, status), daemon=True)]
        for thread in threads:
            thread.start()
        token_file, token = bridge.get("token_file"), code_hash(token)
        while not stop.is_set():
            time.sleep(1.0)
            current = link.load_bridge(queue, name)
            try:
                same_token = current is not None and code_hash(read_token(current)) == token
            except telegram.TelegramError:
                same_token = False
            if (current is None or current.get("token_file") != token_file or not same_token
                    or os.getppid() != parent or not all(thread.is_alive() for thread in threads)):
                stop.set()  # gone, given another token, or orphaned: the tower starts a new one
        for thread in threads:
            thread.join(timeout=link_sync.STOP_GRACE)
        return 0
    finally:
        queue_store.release_owner_lock(guard, remove=False)


_children: dict[str, subprocess.Popen] = {}
_started: dict[str, float] = {}


def running(queue: Path, name: str) -> bool:
    lock = queue_store.acquire_owner_lock(queue, lock_id(name), blocking=False)
    if lock is None:
        return True
    queue_store.release_owner_lock(lock, remove=False)
    return False


def supervise(queue: Path) -> None:
    """Keep one ``_bridge-sync`` per bridge, restarting a dead one no more than every few seconds."""
    for name, child in list(_children.items()):
        if child.poll() is not None:
            del _children[name]
    for bridge in link.bridges(queue):
        name = str(bridge.get("name"))
        if name in _children or running(queue, name):
            continue
        now = time.monotonic()
        if now - _started.get(name, -link_sync.RESTART_GAP * 6) < link_sync.RESTART_GAP * 6:
            continue  # a bad token would otherwise restart every few seconds
        _started[name] = now
        log = link.status_path(queue, name).with_suffix(".log")
        try:
            queue_store.private_directory(log.parent)
            with open(log, "ab") as handle:
                _children[name] = subprocess.Popen(
                    worker_command("_bridge-sync", "--bridge", name, "--queue-dir", str(queue)),
                    stdin=subprocess.DEVNULL, stdout=handle, stderr=handle, close_fds=True)
        except OSError as exc:
            print(f"reins: warning: could not start the {name} bridge: {exc}", file=sys.stderr)
