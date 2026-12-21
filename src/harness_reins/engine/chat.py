"""What a bridge needs from a chat platform, and the text Reins puts through one (docs/design/bridges.md, section 9).

Reins' own rules (pairing, admission, rooms, relaying between machines, topics, the arrival mark) live in
``bridge_sync`` and the tower and see only what is here: events in one shape, and a client with the operations
of ``Platform``. Telegram is the first implementation (``telegram.py``); another platform is another class.

Platform ids (rooms, topics, messages, users) are opaque here: compared, stored and handed back, never computed.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Optional, Protocol

# What a platform can do; a rule that needs one it lacks is simply not used.
RICH = "rich"        # renders Markdown
ROOMS = "rooms"      # many-member chats a bot can be added to
TOPICS = "topics"    # long-lived threads inside a room, which a bot can create
MARK = "mark"        # a small mark on a message (Telegram: a reaction)

# Event kinds
MESSAGE = "message"              # someone wrote; see event() for the fields
JOINED = "joined"                # this bot was added to a room; "by" is who added it
LEFT = "left"                    # this bot was removed from a room
MEMBER_JOINED = "member_joined"  # another bot was added to a room this bot is in; "bots" lists them
MOVED = "moved"                  # the room has a new id ("new_room"), e.g. a Telegram group became a supergroup
TOPIC_CREATED = "topic_created"  # a topic was made in a room; "topic", "title", "sender"
TOPIC_CLOSED = "topic_closed"    # a topic was closed or deleted
TOPIC_REOPENED = "topic_reopened"
MEMBER_LEFT = "member_left"      # another bot left a room this bot is in; "bot" is its id


class ChatError(RuntimeError):
    """A failed call: ``status`` is the platform's error code, or None when it was not reached at all."""

    PERMANENT: tuple[int, ...] = (400, 401, 403, 404)

    def __init__(self, status: Optional[int], text: str) -> None:
        super().__init__(text)
        self.status = status

    @property
    def permanent(self) -> bool:
        """Will not get better by retrying: a bad token, a blocked bot, a malformed request."""
        return self.status in self.PERMANENT


class Platform(Protocol):
    capabilities: frozenset[str]
    text_limit: int

    def me(self) -> tuple[str, str]: ...
    def events(self, cursor: Optional[int], timeout: int) -> tuple[list[dict[str, object]], Optional[int]]: ...
    def send(self, room: object, text: str, reply_to: object = None, topic: object = None) -> list[object]: ...
    def send_markdown(self, room: object, text: str, reply_to: object = None, topic: object = None) -> list[object]: ...
    def upload(self, room: object, path: Path, caption: str = "", reply_to: object = None,
               topic: object = None) -> object: ...
    def download(self, ref: str, destination: Path) -> int: ...
    def mark(self, room: object, message: object) -> None: ...
    def address(self, bot: str) -> str: ...
    def create_topic(self, room: object, title: str) -> object: ...


def event(kind: str, update: int, **fields: object) -> dict[str, object]:
    """One event. A ``message`` has: room, room_kind (private or room), topic, sender, sender_bot (bool),
    sender_name, message_id, text, reply_to, reply_to_sender, addressed (to this bot), files (platform refs),
    unsupported (a kind of message Reins does not pass on), topic_title (when the platform says it)."""
    return {"kind": kind, "update": update, **fields}


# Relaying between machines through a room (section 13) -------------------------------------------------------
# A plain-text message any platform carries as it is: who and what for a person reading the room, then one line
# a machine reads. Only the leading address differs between platforms.

RELAY_TAG = "reins-relay "
RECEIPT_TAG = "reins-receipt "
HELLO_TAG = "reins-hello "


def relay_text(address: str, message: dict[str, object], sender: str, recipient: str) -> str:
    """The room message for ``message`` (a reins.message/1 record), addressed with ``address``."""
    meta = {key: message[key] for key in ("schema", "id", "thread", "hop", "in_reply_to", "wake", "wake_asked",
                                          "created_at", "expires_at", "from", "to", "refs", "requires")
            if key in message}
    return (f"{address}\nFrom: {sender}\nTo: {recipient}\nSubject: {message['subject']}\n\n{message['body']}\n\n"
            f"{RELAY_TAG}{json.dumps(meta, ensure_ascii=False, separators=(',', ':'), sort_keys=True)}")


def parse_relay(text: str) -> Optional[dict[str, object]]:
    """The reins.message/1 record a relay text carries, or None when it is not one."""
    head, sep, tail = text.rpartition("\n\n" + RELAY_TAG)
    if not sep or "\n" in tail:
        return None
    try:
        meta = json.loads(tail)
    except ValueError:
        return None
    lines = head.split("\n", 4)
    if len(lines) < 5 or not lines[3].startswith("Subject: ") or lines[4][:1] != "\n":
        return None
    if not isinstance(meta, dict):
        return None
    return dict(meta, subject=lines[3][len("Subject: "):], body=lines[4][1:])


def receipt_text(address: str, message_id: str, state: str, *, code: Optional[str] = None,
                 reason: Optional[str] = None, recipient: Optional[str] = None) -> str:
    """A one-way rejection receipt posted in a room for a relayed message that could not be delivered."""
    meta: dict[str, object] = {"id": message_id, "state": state}
    if code:
        meta["code"] = code
    if reason:
        meta["reason"] = reason
    who = f" to {recipient}" if recipient else ""
    why = f": {reason}" if reason else ""
    return (f"{address}\nCould not deliver {message_id}{who}{why}.\n\n"
            f"{RECEIPT_TAG}{json.dumps(meta, ensure_ascii=False, separators=(',', ':'), sort_keys=True)}")


def parse_receipt(text: str) -> Optional[dict[str, object]]:
    """The receipt metadata carried by a room rejection notice, or None when it is not one."""
    _, sep, tail = text.rpartition("\n\n" + RECEIPT_TAG)
    if not sep or "\n" in tail:
        return None
    try:
        meta = json.loads(tail)
    except ValueError:
        return None
    return meta if isinstance(meta, dict) else None


def hello_text(address: str, node: str, name: str, since: float,
               resources: Optional[dict[str, int]] = None, bots: Optional[list[str]] = None,
               features: Optional[list[str]] = None) -> str:
    """A machine telling another bot in the room who it is. ``since``: when it accepted the room;
    ``resources``: the room's resources it holds, name -> version (section 20); ``bots``: its extra bots in the
    room, by username, whose sessions speak through them (section 23); ``features``: optional room capabilities."""
    body: dict[str, object] = {"node": node, "name": name, "since": since}
    if resources:
        body["resources"] = resources
    if bots:
        body["bots"] = sorted(bots)
    if features:
        body["features"] = sorted(set(features))
    return f"{address}\n{HELLO_TAG}" + json.dumps(body, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def parse_hello(text: str) -> Optional[dict[str, object]]:
    _, sep, tail = text.rpartition("\n" + HELLO_TAG)
    if not sep:
        return None
    try:
        hello = json.loads(tail)
    except ValueError:
        return None
    if (not isinstance(hello, dict) or not isinstance(hello.get("node"), str) or not isinstance(hello.get("name"), str)
            or not isinstance(hello.get("since"), (int, float)) or isinstance(hello.get("since"), bool)
            or not math.isfinite(hello["since"]) or not 0 < hello["since"] < 1e11):
        return None
    held = hello.get("resources")
    hello["resources"] = ({str(key): value for key, value in held.items() if type(value) is int}
                          if isinstance(held, dict) else {})
    bots = hello.get("bots")
    hello["bots"] = [str(bot).lower() for bot in bots if isinstance(bot, str) and bot][:BOTS_KEPT] \
        if isinstance(bots, list) else []
    features = hello.get("features")
    hello["features"] = [str(item) for item in features if isinstance(item, str) and item][:FEATURES_KEPT] \
        if isinstance(features, list) else []
    return hello


BOTS_KEPT = 20  # extra bots one machine may name in a room
FEATURES_KEPT = 16  # room capability flags one machine may advertise


def addressed_to_all(text: str) -> bool:
    """A machine-read line for every bot in the room, not one: a hello from `reins group sync`."""
    return text.startswith(BROADCAST)


BROADCAST = "Reins: "
