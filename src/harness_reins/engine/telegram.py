"""The Telegram Bot API: the first implementation of a bridge's platform (docs/design/bridges.md, section 9).

Only outbound HTTPS: getMe and getWebhookInfo when pairing, long-polled getUpdates
to receive (turned into the events of ``chat``), sendRichMessage (agent text, as Markdown)
and sendMessage (plain text) to send, setMessageReaction for the arrival mark and
createForumTopic for topics. urllib takes the proxy from the environment, which
the tower fills from service-proxy.env. The token is part of every URL, so no text
this module produces ever contains it.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Optional, Sequence

from . import chat

API_ENV = "REINS_TELEGRAM_API"  # another API base, for tests
DEFAULT_API = "https://api.telegram.org"
TEXT_LIMIT = 4096               # characters in one Telegram message
RICH_LIMIT = 32768              # characters in one rich message (Bot API 10.1)
UNRENDERED = (400, 404)         # a rich message Telegram would not take: its Markdown, or an API without the method
CAPTION_LIMIT = 1024            # characters under a photo or file
DOWNLOAD_LIMIT = 20 * 1024 * 1024   # bytes a bot may download (getFile)
UPLOAD_LIMIT = 50 * 1024 * 1024     # bytes a bot may upload as a document
PHOTO_LIMIT = 10 * 1024 * 1024      # bytes sendPhoto takes; larger images go as documents
PHOTO_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp")
POLL_TIMEOUT = 50               # seconds one getUpdates may wait
SLACK = 20.0                    # seconds of network time on top of a call's own wait
PERMANENT = (400, 401, 403, 404)


MARK = "\U0001F440"            # 👀: the message reached its session
ADDRESS = "/m@"                 # a message for one bot in a group starts with /m@<its username>


class TelegramError(chat.ChatError):
    """A failed Telegram call: ``status`` is Telegram's error code, or None when it was not reached at all."""

    PERMANENT = PERMANENT


class Telegram:
    capabilities = frozenset({chat.RICH, chat.ROOMS, chat.TOPICS, chat.MARK})
    text_limit = TEXT_LIMIT

    def __init__(self, token: str) -> None:
        token = token.strip()
        if not re.fullmatch(r"[0-9]{3,20}:[A-Za-z0-9_-]{20,100}", token):
            raise TelegramError(401, "that is not a Telegram bot token (BotFather gives one like 123456:ABC...)")
        self._token = token
        self._base = (os.environ.get(API_ENV, "").strip() or DEFAULT_API).rstrip("/")
        if not re.match(r"https?://[^/\s]+", self._base):
            raise TelegramError(None, f"{API_ENV} must be an http(s) address")

    def _scrub(self, text: str) -> str:
        return text.replace(self._token, "<token>")

    def call(self, method: str, params: Optional[dict[str, object]] = None, *, wait: float = 0,
             body: Optional[bytes] = None, content_type: str = "application/json") -> object:
        try:  # the URL holds the token: even building the request is inside, so no error can show it
            request = urllib.request.Request(f"{self._base}/bot{self._token}/{method}",
                                             data=body if body is not None else json.dumps(params or {}).encode("utf-8"),
                                             headers={"Content-Type": content_type}, method="POST")
            with urllib.request.urlopen(request, timeout=wait + SLACK) as response:
                answer = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                answer = json.loads(exc.read().decode("utf-8"))
            except (OSError, ValueError, UnicodeError):
                raise TelegramError(exc.code, self._scrub(f"Telegram answered HTTP {exc.code}")) from None
        except Exception as exc:  # noqa: BLE001 - urllib and http.client raise several kinds, some with the URL
            reason = getattr(exc, "reason", exc)
            raise TelegramError(None, self._scrub(f"cannot reach the Telegram API: {reason}")) from None
        if not isinstance(answer, dict):
            raise TelegramError(None, "the Telegram API answered something that is not JSON")
        if not answer.get("ok"):
            status = answer.get("error_code")
            raise TelegramError(status if isinstance(status, int) else None,
                                self._scrub(f"Telegram {status}: {answer.get('description')}"))
        return answer.get("result")

    def me(self) -> tuple[str, str]:
        """(the bot's numeric id, which never changes, and its username); fails when the token is not valid."""
        me = self.call("getMe")
        if not isinstance(me, dict) or not me.get("is_bot") or not isinstance(me.get("id"), int):
            raise TelegramError(401, "that token does not belong to a bot")
        return str(me["id"]), str(me.get("username") or me["id"])

    def download(self, file_id: str, destination: Path) -> int:
        """Fetch a file someone sent the bot to ``destination``; its size. Refuses one over the bot limit."""
        info = self.call("getFile", {"file_id": file_id})
        if not isinstance(info, dict) or not isinstance(info.get("file_path"), str):
            raise TelegramError(400, "Telegram 400: the file is not available to the bot")
        if int(info.get("file_size") or 0) > DOWNLOAD_LIMIT:
            raise TelegramError(400, "Telegram 400: file is too big")
        try:
            with urllib.request.urlopen(f"{self._base}/file/bot{self._token}/{info['file_path']}",
                                        timeout=120) as response:
                data = response.read(DOWNLOAD_LIMIT + 1)
        except Exception as exc:  # noqa: BLE001 - the URL holds the token; see call()
            reason = getattr(exc, "reason", exc)
            raise TelegramError(None, self._scrub(f"cannot reach the Telegram API: {reason}")) from None
        if len(data) > DOWNLOAD_LIMIT:
            raise TelegramError(400, "Telegram 400: file is too big")
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(f".{destination.name}.part")
        with open(temporary, "wb") as handle:
            os.chmod(temporary, 0o600)
            handle.write(data)
        os.replace(temporary, destination)
        return len(data)

    def upload(self, chat: int, path: Path, caption: str = "", reply_to: Optional[int] = None,
               topic: Optional[int] = None) -> int:
        """Send one file, as a photo when it is a small enough image; its message id."""
        size = path.stat().st_size
        photo = path.suffix.lower() in PHOTO_SUFFIXES and size <= PHOTO_LIMIT
        method, field = ("sendPhoto", "photo") if photo else ("sendDocument", "document")
        fields: dict[str, str] = {"chat_id": str(chat)}
        if caption:
            fields["caption"] = caption[:CAPTION_LIMIT]
        if reply_to is not None:
            fields["reply_parameters"] = json.dumps({"message_id": reply_to, "allow_sending_without_reply": True})
        if topic is not None:
            fields["message_thread_id"] = str(topic)
        boundary = uuid.uuid4().hex
        parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode("utf-8")
                 for name, value in fields.items()]
        filename = path.name.replace('"', "_").replace("\r", "_").replace("\n", "_")
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="{filename}"\r\n'
                     f"Content-Type: application/octet-stream\r\n\r\n".encode("utf-8") + path.read_bytes() + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        message = self.call(method, body=b"".join(parts), content_type=f"multipart/form-data; boundary={boundary}",
                            wait=120)
        if not isinstance(message, dict) or not isinstance(message.get("message_id"), int):
            raise TelegramError(None, "Telegram did not say which message it made")
        return int(message["message_id"])

    def check(self) -> str:
        """The bot's username; fails when the token is not valid."""
        return self.me()[1]

    def webhook(self) -> str:
        """The bot's webhook URL, empty when it has none (a webhook and getUpdates cannot both work)."""
        info = self.call("getWebhookInfo")
        return str(info.get("url") or "") if isinstance(info, dict) else ""

    def poll(self, offset: Optional[int], timeout: int = POLL_TIMEOUT) -> list[dict[str, object]]:
        params: dict[str, object] = {"timeout": timeout, "allowed_updates": ["message", "my_chat_member"]}
        if offset is not None:
            params["offset"] = offset
        updates = self.call("getUpdates", params, wait=timeout)
        return [update for update in updates if isinstance(update, dict)] if isinstance(updates, list) else []

    def send(self, chat: int, text: str, reply_to: Optional[int] = None, topic: Optional[int] = None) -> list[int]:
        """Send ``text`` as plain text, in parts when it is long; the message ids, in order."""
        sent: list[int] = []
        for number, part in enumerate(split(text)):
            params: dict[str, object] = {"chat_id": chat, "text": part}
            if reply_to is not None and number == 0:
                params["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
            if topic is not None:
                params["message_thread_id"] = topic
            message = self.call("sendMessage", params)
            if isinstance(message, dict) and isinstance(message.get("message_id"), int):
                sent.append(int(message["message_id"]))
        return sent

    def send_markdown(self, chat: int, text: str, reply_to: Optional[int] = None,
                      topic: Optional[int] = None) -> list[int]:
        """Send an agent's ``text`` as a rich message, so its Markdown shows formatted; the message ids, in order.

        A part Telegram refuses to render (Markdown it cannot read, an image it cannot fetch) goes as plain text
        instead, so a message is never lost to its formatting.
        """
        sent: list[int] = []
        for number, part in enumerate(split(text, RICH_LIMIT)):
            reply = reply_to if number == 0 else None
            params: dict[str, object] = {"chat_id": chat, "rich_message": {"markdown": part}}
            if reply is not None:
                params["reply_parameters"] = {"message_id": reply, "allow_sending_without_reply": True}
            if topic is not None:
                params["message_thread_id"] = topic
            try:
                message = self.call("sendRichMessage", params)
            except TelegramError as exc:
                if exc.status not in UNRENDERED:
                    raise
                sent += self.send(chat, part, reply, topic)
                continue
            if isinstance(message, dict) and isinstance(message.get("message_id"), int):
                sent.append(int(message["message_id"]))
        return sent

    def mark(self, chat: int, message: int) -> None:
        """Put 👀 on a message; nothing when Telegram will not (an old message, a chat that allows no reactions)."""
        try:
            self.call("setMessageReaction", {"chat_id": chat, "message_id": message,
                                             "reaction": [{"type": "emoji", "emoji": MARK}]})
        except TelegramError:
            pass

    def address(self, bot: str) -> str:
        return f"{ADDRESS}{bot}"

    def admins(self, chat: int) -> list[dict[str, object]]:
        """The group's administrators: {id, name (username), bot}. Bots made admin are how a bot finds the
        other bots in a group, since it never sees the ones added before it join."""
        members = self.call("getChatAdministrators", {"chat_id": chat})
        found = []
        for member in members if isinstance(members, list) else []:
            user = member.get("user") if isinstance(member, dict) else None
            if isinstance(user, dict):
                found.append({"id": user.get("id"), "name": user.get("username"), "bot": bool(user.get("is_bot"))})
        return found

    def create_topic(self, chat: int, title: str) -> int:
        """Make a forum topic; its message_thread_id."""
        topic = self.call("createForumTopic", {"chat_id": chat, "name": title[:128]})
        if not isinstance(topic, dict) or not isinstance(topic.get("message_thread_id"), int):
            raise TelegramError(None, "Telegram did not say which topic it made")
        return int(topic["message_thread_id"])

    def events(self, cursor: Optional[int], timeout: int = POLL_TIMEOUT,
               me: Optional[tuple[str, str]] = None) -> tuple[list[dict[str, object]], Optional[int]]:
        """getUpdates as ``chat`` events, and the cursor after them. ``me``: this bot's (id, username)."""
        updates = self.poll(cursor, timeout)
        ids = [int(update["update_id"]) for update in updates if isinstance(update.get("update_id"), int)]
        items: list[dict[str, object]] = []
        for update in updates:
            try:  # one update Reins cannot read is skipped, never left to block every later one
                items += to_events(update, me)
            except Exception:  # noqa: BLE001 - whatever a malformed update raises
                continue
        return items, (max(ids) + 1 if ids else cursor)


def _room_kind(chat_record: dict) -> str:
    return "private" if chat_record.get("type") == "private" else "room"


def to_events(update: dict, me: Optional[tuple[str, str]] = None) -> list[dict[str, object]]:
    """One Telegram update as zero or more ``chat`` events."""
    number = update.get("update_id")
    if not isinstance(number, int):
        return []
    own_id, own_name = me if me else ("", "")
    member = update.get("my_chat_member")
    if isinstance(member, dict):
        room = member.get("chat") or {}
        if room.get("type") == "private":
            return []  # the person blocked or unblocked the bot: not a room
        status = (member.get("new_chat_member") or {}).get("status")
        by = (member.get("from") or {}).get("id")
        if status in ("member", "administrator"):
            return [chat.event(chat.JOINED, number, room=room.get("id"), by=by, title=room.get("title"),
                               forum=bool(room.get("is_forum")), admin=status == "administrator")]
        if status in ("left", "kicked"):
            return [chat.event(chat.LEFT, number, room=room.get("id"), by=by)]
        return []
    message = update.get("message")
    if not isinstance(message, dict):
        return []
    room = message.get("chat") or {}
    sender = message.get("from") or {}
    topic = message.get("message_thread_id") if message.get("is_topic_message") else None
    if isinstance(message.get("migrate_to_chat_id"), int):
        return [chat.event(chat.MOVED, number, room=room.get("id"), new_room=message["migrate_to_chat_id"])]
    if isinstance(message.get("new_chat_members"), list):
        bots = [{"id": item.get("id"), "name": item.get("username")} for item in message["new_chat_members"]
                if isinstance(item, dict) and item.get("is_bot") and str(item.get("id")) != own_id]
        return [chat.event(chat.MEMBER_JOINED, number, room=room.get("id"), bots=bots, by=sender.get("id"))] if bots else []
    gone = message.get("left_chat_member")
    if isinstance(gone, dict):
        return ([chat.event(chat.MEMBER_LEFT, number, room=room.get("id"), bot=gone.get("id"))]
                if gone.get("is_bot") and str(gone.get("id")) != own_id else [])
    if isinstance(message.get("forum_topic_created"), dict):
        return [chat.event(chat.TOPIC_CREATED, number, room=room.get("id"), topic=message.get("message_thread_id"),
                           title=message["forum_topic_created"].get("name"), sender=sender.get("id"),
                           sender_bot=bool(sender.get("is_bot")))]
    if "forum_topic_closed" in message:
        return [chat.event(chat.TOPIC_CLOSED, number, room=room.get("id"), topic=message.get("message_thread_id"))]
    if "forum_topic_reopened" in message:
        return [chat.event(chat.TOPIC_REOPENED, number, room=room.get("id"), topic=message.get("message_thread_id"))]
    text = message.get("text") if isinstance(message.get("text"), str) else message.get("caption")
    text = text if isinstance(text, str) else ""
    mentions: set[str] = set()
    if not text and isinstance(message.get("rich_message"), dict):  # what a bot sends with sendRichMessage
        text = _rich_text(message["rich_message"].get("blocks"), mentions).strip()
    reply = message.get("reply_to_message") if isinstance(message.get("reply_to_message"), dict) else None
    # In a topic, a message that answers nothing is sent as a reply to the topic's first message: not a reply.
    if reply is not None and topic is not None and reply.get("message_id") == topic:
        topic_title = (reply.get("forum_topic_created") or {}).get("name")
        reply = None
    else:
        topic_title = None
    reply_sender = (reply.get("from") or {}).get("id") if reply else None
    mentions.update(name.lower() for name in MENTION.findall(text))
    addressed = (reply_sender is not None and str(reply_sender) == own_id) or (
        bool(own_name) and own_name.lower() in mentions)
    files = []
    photos = message.get("photo")
    if isinstance(photos, list) and photos and isinstance(photos[-1], dict):
        files.append({"kind": "photo", "ref": photos[-1].get("file_id"), "size": photos[-1].get("file_size"),
                      "name": "photo.jpg"})  # the largest size comes last
    document = message.get("document")
    if isinstance(document, dict):
        files.append({"kind": "document", "ref": document.get("file_id"), "size": document.get("file_size"),
                      "name": document.get("file_name")})
    unsupported = not files and any(kind in message for kind in UNSUPPORTED_KINDS)
    if not text.strip() and not files and not unsupported:
        return []  # a service message (a pin, a new title, a renamed topic...): nothing anyone wrote
    return [chat.event(chat.MESSAGE, number, room=room.get("id"), room_kind=_room_kind(room), topic=topic,
                       forum=bool(room.get("is_forum")), title=room.get("title"), mentions=sorted(mentions),
                       topic_title=topic_title, sender=sender.get("id"), sender_bot=bool(sender.get("is_bot")),
                       sender_name=sender.get("username"), message_id=message.get("message_id"), text=text,
                       reply_to=reply.get("message_id") if reply else None, reply_to_sender=reply_sender,
                       addressed=addressed, files=files, unsupported=unsupported, date=message.get("date"))]


UNSUPPORTED_KINDS = ("voice", "video", "audio", "sticker", "animation", "video_note")
MENTION = re.compile(r"(?:(?<=/m)|(?<![A-Za-z0-9_.]))@([A-Za-z][A-Za-z0-9_]{3,31})")  # @name or /m@name, anywhere


RICH_DEPTH = 12  # deeper nesting than any real message is not read further


def _rich_text(node: object, mentions: set[str], depth: int = 0) -> str:
    """The words of a rich message's blocks, a block a line; the usernames it mentions go into ``mentions``."""
    if isinstance(node, str):
        return node
    if depth > RICH_DEPTH:
        return ""
    if isinstance(node, list):
        return "".join(_rich_text(item, mentions, depth + 1) for item in node)
    if not isinstance(node, dict):
        return ""
    if node.get("type") == "mention" and isinstance(node.get("username"), str):
        mentions.add(node["username"].lower())
    words = _rich_text(node.get("text"), mentions, depth + 1) if "text" in node else ""
    if isinstance(node.get("code"), str):
        words += node["code"]
    inner = "".join(_rich_text(node.get(key), mentions, depth + 1) for key in ("blocks", "items", "rows", "cells") if key in node)
    label = f"{node['label']} " if isinstance(node.get("label"), str) else ""
    if "blocks" in node or "items" in node or "rows" in node or "cells" in node:
        return label + words + ("\n" if words else "") + inner
    return label + words + ("\n" if node.get("type") in BLOCK_KINDS else "")


BLOCK_KINDS = ("paragraph", "heading", "code", "quote", "pre", "blockquote")


def split(text: str, limit: int = TEXT_LIMIT) -> list[str]:
    """Parts of at most ``limit`` characters, cut at a line break where one is near."""
    text = text if text.strip() else "(empty)"
    parts: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n", limit // 2, limit)
        cut = cut if cut > 0 else limit
        parts.append(text[:cut])
        text = text[cut:].lstrip("\n")
    parts.append(text)
    return parts


# What a Telegram failure means, in words that need no digging. First match wins.
_CAUSES: Sequence[tuple[str, str]] = (
    (r"Telegram 401|not a Telegram bot token|does not belong to a bot",
     "the bot token is not valid (reset in BotFather?); get it again and run `reins bridge telegram` once more"),
    (r"Telegram 409", "another program is receiving this bot's messages (Claude Code's Telegram plugin, say); "
                      "one bot can have only one receiver"),
    (r"bot was blocked by the user", "you blocked the bot in Telegram; unblock it there"),
    (r"chat not found", "the paired chat is gone; pair again with `reins bridge telegram`"),
    (r"Telegram 429", "Telegram is rate-limiting this bot; it continues by itself"),
    (r"file is too big|too large|Request Entity Too Large", "the file is over Telegram's limit for bots "
                                                            "(20 MB to receive, 50 MB to send)"),
    (r"cannot reach the Telegram API|timed out|Connection|Name or service|proxy",
     "the Telegram API cannot be reached; check this machine's network and the proxy in the Reins service "
     "(service-proxy.env)"),
)


def diagnose(text: str, where: str = "") -> str:
    for pattern, cause in _CAUSES:
        if re.search(pattern, text):
            return cause
    return "the last call to Telegram failed (the error is below); the bridge keeps retrying"
