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
from . import chat, link_sync, resources, rooms, telegram

PAIRING_SECONDS = 600
STRANGER_ALERT_SECONDS = 86400
SEND_POLL = 0.5
BACKOFF_FIRST = 2.0
BACKOFF_LIMIT = 300.0
UNSUPPORTED = "Only text, photos and files reach the session for now."
TOO_BIG = "That file is over 20 MB, the most a Telegram bot can receive."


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


def _pair(queue: Path, name: str, bot: telegram.Telegram, item: Mapping[str, object]) -> bool:
    """A `/pair <code>` from a private chat while pairing is open: bind that chat. Whether it did."""
    text = item.get("text")
    if not isinstance(text, str) or not text.startswith("/pair ") or item.get("room_kind") != "private":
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
        bridge.update(chat=int(item["room"]), user=int(item["sender"]), paired_at=results.timestamp(time.time()))
        link.save_bridge(queue, bridge)
    finally:
        queue_store.release_owner_lock(guard, remove=False)
    bot.send(int(item["room"]), f"Paired: messages here now reach the Reins session {bridge['to']}, and it writes to you "
                                f"as {bridge['as']}@{name}.")
    return True


def receive_once(queue: Path, name: str, bot: telegram.Telegram, offset: Optional[int], wait: int,
                 identity: str) -> Optional[int]:
    """One round of events; the next cursor. Writes to inbound before the cursor moves.

    ``identity`` is the bot this poller's own token belongs to; every record carries it, so nothing fetched
    through a bot the bridge no longer uses can pass as the new one's.
    """
    known = link.load_bridge(queue, name) or {}
    events, cursor = bot.events(offset, wait, (identity, str(known.get("bot") or "")))
    if cursor == offset:
        return offset
    bridge = link.load_bridge(queue, name) or {}
    if str(bridge.get("bot_id")) != identity:
        return offset  # the bridge moved to another bot: leave it all to the poller that is started for that
    for item in events:
        if bridge.get("chat") is None:
            if item["kind"] == chat.MESSAGE and _pair(queue, name, bot, item):
                bridge = link.load_bridge(queue, name) or {}
            continue  # nothing but a pairing is listened to before one exists
        if item["kind"] == chat.MESSAGE and item.get("room_kind") == "private":
            _private(queue, name, bot, identity, bridge, item)
            continue
        try:
            rooms.handle(queue, name, bot, identity, bridge, item)
        except (chat.ChatError, ValueError, KeyError, TypeError) as exc:
            # One update a group made unusable must not hold back the rest, the private chat's included: it is
            # dropped with an alert. Only a failure that may pass (the network, a rate limit) repeats the round.
            if isinstance(exc, chat.ChatError) and not exc.permanent:
                raise
            rooms._alert(queue, name, f"update-{item.get('update')}",
                         f"an update from a group could not be handled and was dropped: {exc}")
    link.save_offset(queue, name, int(cursor), identity)  # tagged: a late write by an old poller is ignored
    return cursor


def _private(queue: Path, name: str, bot: telegram.Telegram, identity: str, bridge: Mapping[str, object],
             item: Mapping[str, object]) -> None:
    """A message in a private chat: the paired person's goes to the bound session, anyone else's is dropped."""
    if item.get("room") != bridge.get("chat") or item.get("sender") != bridge.get("user"):
        _stranger(queue, name, item.get("room"))
        return
    text = str(item.get("text") or "")
    if text.startswith("/pair"):
        return  # the pairing itself, read again, or a second one: never a message for the session
    room, own_id = int(item["room"]), item.get("message_id")
    if _team_command(queue, bot, text, room, own_id):
        return  # the paired person's own team command: done here, never passed to a session
    spool(queue, name, bot, identity, item)


def spool(queue: Path, name: str, bot: telegram.Telegram, identity: str, item: Mapping[str, object],
          **extra: object) -> None:
    """Write one message from the paired person to inbound, with its files; ``extra`` goes into the record."""
    room, own_id = item["room"], item.get("message_id")
    attachments = _fetch(queue, name, bot, identity, int(item["update"]), item, room, own_id, extra.get("topic"))
    if attachments is None:
        return  # answered already: too big, or a kind not passed on
    text = str(item.get("text") or "")
    if not attachments and not text.strip():
        if not extra.get("from_bot"):  # never answer another bot: two bots could answer each other forever
            bot.send(room, UNSUPPORTED, own_id, extra.get("topic"))
        return
    record = {"kind": "message", "bot": identity, "update_id": item["update"], "message_id": own_id,
              "text": text, "attachments": attachments, "reply_to": item.get("reply_to"), "date": item.get("date"),
              **extra}
    link.spool_write(link.inbound(queue, name), f"u-{item['update']}.json",
                     json.dumps(record, ensure_ascii=False).encode("utf-8"))


def notice(queue: Path, name: str, session: str, subject: str, body: str) -> None:
    """A note from Reins for a session here (a topic it lost, a pairing done); the tower admits it."""
    link.spool_write(link.inbound(queue, name), f"n-{time.time_ns()}.json",
                     json.dumps({"kind": "notice", "bot": str((link.load_bridge(queue, name) or {}).get("bot_id")),
                                 "session": session, "subject": subject, "body": body},
                                ensure_ascii=False).encode("utf-8"))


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


def _fetch(queue: Path, name: str, bot: telegram.Telegram, identity: str, update: int, item: Mapping[str, object],
           room: object, own_id: object, topic: object = None) -> Optional[list[dict[str, object]]]:
    """Download what came with a message into the bridge's attachments; None when it was answered instead."""
    if item.get("unsupported"):
        bot.send(room, UNSUPPORTED, own_id, topic)
        return None
    found = []
    for entry in item.get("files") or []:
        filename = ("photo.jpg" if entry.get("kind") == "photo" else _safe_name(entry.get("name"), "file"))
        if int(entry.get("size") or 0) > telegram.DOWNLOAD_LIMIT:
            bot.send(room, TOO_BIG, own_id, topic)
            return None
        target = link.attachments_dir(queue, name) / f"in-{identity}-{update}" / filename
        try:
            size = target.stat().st_size if target.is_file() else bot.download(str(entry["ref"]), target)
        except chat.ChatError as exc:
            if not exc.permanent:
                raise  # the whole round again; the offset has not moved
            bot.send(room, TOO_BIG if "too big" in str(exc) else f"That file could not be fetched: {exc}", own_id, topic)
            return None
        found.append({"kind": entry.get("kind"), "name": filename, "size": size, "path": str(target)})
    return found


def _stranger(queue: Path, name: str, room: object, what: str = "a chat other than the paired one wrote to") -> None:
    """Someone other than the paired chat: drop it, answer nothing, and tell a person at most once a day."""
    key = f"stranger-{room}"
    for alert in link.alerts(queue):
        if alert.get("key") == key and isinstance(alert.get("epoch"), (int, float)) \
                and time.time() - alert["epoch"] < STRANGER_ALERT_SECONDS:
            return
    guard = link.lock(queue)
    try:
        link.save_alert(queue, f"bridge:{name}:{key}", {
            "at": results.timestamp(time.time()), "epoch": time.time(), "key": key, "kind": "link", "thread": None,
            "from": name, "to": "this machine",
            "reason": f"{what} the {name} bot; it was dropped and not answered"})
    finally:
        queue_store.release_owner_lock(guard, remove=False)


def _upload(bot: telegram.Telegram, chat_id: object, path: Path, caption: str, reply_to: object,
            topic: object = None) -> list[object]:
    if not path.is_file():
        raise telegram.TelegramError(400, f"Telegram 400: the attachment {path.name} is gone")
    return [bot.upload(chat_id, path, caption, reply_to, topic)]


def _deliver(bot: telegram.Telegram, chat_id: object, text: str, reply_to: object, files: list[Path],
             progress: Mapping[str, object], save: Callable[[dict[str, object]], None],
             topic: object = None) -> list[object]:
    """Text, files or both; the platform's message ids in order. A short text rides as the first file's caption.

    ``progress`` is what an earlier try already sent and ``save`` records each part once it went, so a try
    that fails halfway is followed by one that sends only the rest.
    """
    parts: list[Callable[[], list[object]]] = []
    caption = text
    if not files or len(text) > telegram.CAPTION_LIMIT:
        parts.append(functools.partial(bot.send_markdown, chat_id, text, reply_to, topic))
        caption, reply_to = "", None
    for number, path in enumerate(files):
        parts.append(functools.partial(_upload, bot, chat_id, path, caption if number == 0 else "",
                                       reply_to if number == 0 else None, topic))
    done = int(progress.get("parts") or 0)
    ids = list(progress.get("ids") or [])
    for part in parts[done:]:
        ids += part()
        done += 1
        save(dict(progress, parts=done, ids=ids))
    return ids


TOPIC_GONE = ("thread not found", "topic_closed", "topic_deleted", "TOPIC_CLOSED", "TOPIC_DELETED")
ANNOUNCE = "This topic now belongs to {session} on {machine}. To change that, tell the secretary in General."


def _topic(queue: Path, name: str, bot: telegram.Telegram, record: Mapping[str, object],
           progress: dict[str, object], save: Callable[[dict[str, object]], None]) -> object:
    """The topic a message goes to, making the session's first one now when it has none (section 15)."""
    if "topic" in progress:
        return progress["topic"]
    topic, session, room = record.get("topic"), record.get("create_topic"), record.get("room")
    if session is not None:
        home = rooms.home(queue, name, room)  # an extra bot makes the topic; the main bridge keeps it (section 23)
        binding = next((value for value in link.load_rooms(queue, home)["topics"].values()
                        if value.get("room") == room and value.get("session") == session), None)
        if binding is not None:  # an earlier message made it
            topic = None if binding.get("closed") else binding.get("topic")
        else:
            topic = bot.create_topic(room, str(session))
            def bind(state: dict) -> None:
                state["topics"][rooms._key(room, topic)] = {"room": room, "topic": topic, "session": session,
                                                             "title": session, "at": time.time()}
            rooms._update(queue, home, bind)
            announce(queue, name, bot, room, topic, str(session))
    save(dict(progress, topic=topic))
    return topic


def announce(queue: Path, name: str, bot: telegram.Telegram, room: object, topic: object, session: str) -> None:
    """Say in the topic that it is ``session``'s now, and remember the note's number: the latest note in a topic
    decides whose it is, on every machine (section 19)."""
    ids = bot.send(room, ANNOUNCE.format(session=session, machine=rooms.identity(queue)[1]), None, topic)
    def mark(state: dict) -> None:
        binding = state["topics"].get(rooms._key(room, topic))
        if binding is not None and binding.get("session") == session and ids:
            binding["announced"] = max(int(binding.get("announced") or 0), int(ids[0]))
    rooms._update(queue, rooms.home(queue, name, room), mark)


def _close_topic(queue: Path, name: str, room: object, topic: object) -> None:
    """A topic Telegram says is closed or gone: its session writes in General from now on."""
    def close(state: dict) -> None:
        binding = state["topics"].get(rooms._key(room, topic))
        if binding is not None:
            binding["closed"] = True
    rooms._update(queue, rooms.home(queue, name, room), close)


def _relay(queue: Path, name: str, bot: telegram.Telegram, record: Mapping[str, object]) -> list[object]:
    """A message for another machine, in plain text so it arrives exactly; a long one as a file."""
    room = record["room"]
    text = chat.relay_text(bot.address(str(record["to_bot"])), record["message"], str(record["sender"]),
                           str(record["recipient"]))
    if len(text) <= bot.text_limit - 200:  # a margin: Telegram counts some characters as two
        return bot.send(room, text, record.get("reply_to"), record.get("topic"))
    path = link.attachments_dir(queue, name) / f"out-{record['id']}" / RELAY_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))  # the same bytes on every system: no \r\n on Windows
    head = text.split("\n\n", 1)[0]
    return [bot.upload(room, path, head[:telegram.CAPTION_LIMIT], record.get("reply_to"), record.get("topic"))]


RELAY_FILE = "reins-relay.txt"
ROOM_PER_MINUTE = 20  # messages one bot posts in one room a minute; more wait (Telegram's own limit for groups)
_room_sends: dict[str, list[float]] = {}  # "bot:room" -> when it posted there: each bot counts on its own


def _room_busy(key: str, now: float) -> bool:
    recent = [at for at in _room_sends.get(key, []) if now - at < 60]
    _room_sends[key] = recent
    return len(recent) >= ROOM_PER_MINUTE


def _to_person(queue: Path, name: str, bot: telegram.Telegram, record: dict, room: object, files: list[Path],
               save: Callable[[dict[str, object]], None]) -> list[object]:
    """A session's message to the person: privately, or in the group in its topic; a gone topic means General."""
    topic = (_topic(queue, name, bot, record, dict(record.get("progress") or {}), save)
             if record.get("room") is not None else None)
    try:
        return _deliver(bot, room, str(record.get("text") or ""), record.get("reply_to"), files,
                        dict(record.get("progress") or {}), save, topic)
    except chat.ChatError as exc:
        if topic is None or exc.status != 400 or not any(word in str(exc) for word in TOPIC_GONE):
            raise
    _close_topic(queue, name, room, topic)
    save(dict(record.get("progress") or {}, topic=None))
    return _deliver(bot, room, str(record.get("text") or ""), None, files, dict(record.get("progress") or {}), save)


def send_once(queue: Path, name: str, bot: telegram.Telegram, identity: str) -> int:
    """Send what waits in the outbox; how many went. A refusal for good becomes a failed receipt."""
    bridge = link.load_bridge(queue, name) or {}
    if bridge.get("chat") is None or str(bridge.get("bot_id")) != identity:
        return 0
    count = 0
    for path in link.spool_files(link.outbox(queue, name), 100):
        if count >= 20:
            break
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            link.spool_remove(path)
            continue
        if record.get("kind") in ("mark", "notice", "announce", "discover"):  # best effort: never retried or an error
            try:
                if record["kind"] == "discover":  # reins group sync: greet the room's bots not met yet (section 25)
                    rooms.discover(queue, name, bot, record.get("room"), force=True)
                elif record["kind"] == "mark":
                    bot.mark(record.get("room"), record.get("message_id"))
                elif record["kind"] == "announce":
                    announce(queue, name, bot, record.get("room"), record.get("topic"), str(record.get("session")))
                else:
                    ids = bot.send(record.get("room"), str(record.get("text") or ""), record.get("reply_to"),
                                   record.get("topic"))
                    if record.get("ask") and ids:  # a pairing question: the person's answer to it counts
                        from . import group_pairing
                        group_pairing.asked(queue, name, str(record["ask"]), ids[0])
            except chat.ChatError as exc:
                if not exc.permanent:
                    raise
            link.spool_remove(path)
            count += 1
            continue
        if record.get("kind") == "resource":  # a resource to publish in the room (section 20)
            try:
                resources.publish(queue, name, bot, identity, record)
            except chat.ChatError as exc:
                if not exc.permanent:
                    raise
                rooms._alert(queue, name, f"resource-{record.get('name')}",
                             f"the resource {record.get('name')} could not be posted in the group: {exc}")
            link.spool_remove(path)
            count += 1
            continue
        if record.get("kind") == "relay_receipt":
            room = record.get("room")
            if room is not None and _room_busy(f"{identity}:{room}", time.time()):
                continue
            if room is not None:
                _room_sends.setdefault(f"{identity}:{room}", []).append(time.time())
            try:
                text = chat.receipt_text(
                    bot.address(str(record["to_bot"])), str(record["id"]), str(record["state"]),
                    code=str(record["code"]) if record.get("code") else None,
                    reason=str(record["reason"]) if record.get("reason") else None,
                    recipient=str(record["recipient"]) if record.get("recipient") else None)
                bot.send(room, text, record.get("reply_to"), record.get("topic"))
            except chat.ChatError as exc:
                if not exc.permanent:
                    raise
            link.spool_remove(path)
            count += 1
            continue
        room = record.get("room") if record.get("room") is not None else bridge["chat"]
        if record.get("room") is not None and rooms._key(room) not in link.load_rooms(queue, name)["rooms"]:
            main = rooms.main_bridge(queue, room)
            if main is not None and main != name:  # an extra bot that left the room: its main bot says it
                link.spool_write(link.outbox(queue, main), path.name, path.read_bytes())
                link.spool_remove(path)
                continue
        if record.get("room") is not None:
            if _room_busy(f"{identity}:{room}", time.time()):
                continue  # this bot's minute in the room is full: the file waits for the next round
            _room_sends[f"{identity}:{room}"].append(time.time())
        receipt: dict[str, object] = {"kind": "receipt", "bot": identity, "id": record.get("id"), "at": time.time(),
                                      "room": record.get("room")}
        def save(progress: dict[str, object], path: Path = path, record: dict = record) -> None:
            record["progress"] = progress
            link.spool_write(path.parent, path.name, json.dumps(record, ensure_ascii=False).encode("utf-8"))

        try:
            if record.get("kind") == "relay":
                ids = _relay(queue, name, bot, record)
            else:
                files = [Path(str(item)) for item in record.get("attachments") or []]
                try:
                    ids = _to_person(queue, name, bot, record, room, files, save)
                except chat.ChatError as exc:
                    if record.get("room") is None or not exc.permanent or (record.get("progress") or {}).get("parts"):
                        raise
                    # The group will not take it (no right to make topics, the bot was removed unnoticed...):
                    # the person still gets it, privately.
                    rooms._alert(queue, name, f"room-send-{room}", f"the {name} bot could not write in the group "
                                                                   f"{room} ({exc}); it wrote privately instead")
                    record["room"], record["progress"], receipt["room"] = None, {}, None
                    ids = _deliver(bot, bridge["chat"], str(record.get("text") or ""), None, files, {}, save)
            receipt.update(state="published", telegram_ids=ids)
        except chat.ChatError as exc:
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
