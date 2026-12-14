"""Rooms: the paired person's group chats, where machines relay messages and topics map to sessions
(docs/design/bridges.md, sections 13 and 15). Platform-neutral: it sees ``chat`` events only.

Runs inside ``_bridge-sync``. It decides, never admits: what is for a session here goes to inbound, as
everything a bridge fetches does, and the tower admits it.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Mapping, Optional

from ..core import linkwire, results
from ..store import link
from ..store import records as queue_store
from . import chat


def _key(room: object, topic: object = None) -> str:
    return f"{room}" if topic is None else f"{room}:{topic}"


def _update(queue: Path, name: str, change) -> dict[str, dict]:
    """Change a bridge's rooms record under the link lock; the record after."""
    guard = link.lock(queue)
    try:
        record = link.load_rooms(queue, name)
        change(record)
        link.save_rooms(queue, name, record)
        return record
    finally:
        queue_store.release_owner_lock(guard, remove=False)


def _alert(queue: Path, name: str, key: str, reason: str) -> None:
    guard = link.lock(queue)
    try:
        for alert in link.alerts(queue):
            if alert.get("key") == key and isinstance(alert.get("epoch"), (int, float)) \
                    and time.time() - alert["epoch"] < 86400:
                return
        link.save_alert(queue, f"bridge:{name}:{key}", {
            "at": results.timestamp(time.time()), "epoch": time.time(), "key": key, "kind": "link", "thread": None,
            "from": name, "to": "this machine", "reason": reason})
    finally:
        queue_store.release_owner_lock(guard, remove=False)


def identity(queue: Path) -> tuple[str, str]:
    """This machine's node id and the name it gives itself in rooms."""
    guard = link.lock(queue)
    try:
        return link.node_id(queue), linkwire.own_alias()
    finally:
        queue_store.release_owner_lock(guard, remove=False)


def owner_elsewhere(queue: Path, name: str, room: object) -> Optional[str]:
    """Another bridge on this machine that already has ``room``: one machine takes a room through one bot."""
    for other in link.bridges(queue):
        other_name = str(other.get("name"))
        if other_name != name and _key(room) in link.load_rooms(queue, other_name)["rooms"]:
            return other_name
    return None


def owns_general(queue: Path, name: str, room: object, node: Optional[str] = None) -> bool:
    """Whether this machine answers the person in the room's General: the machine that accepted it first.
    ``node``: this machine's, when the caller already holds the link lock."""
    record = link.load_rooms(queue, name)
    mine = record["rooms"].get(_key(room))
    if mine is None:
        return False
    node = node or identity(queue)[0]
    own = (float(mine.get("since") or 0), node)
    return all(own <= (float(other.get("since") or 0), str(other.get("node")))
               for other in record["machines"].values() if other.get("room") == mine.get("id"))


def handle(queue: Path, name: str, bot, me: str, bridge: Mapping[str, object], item: Mapping[str, object]) -> None:
    from . import bridge_sync  # spool and the stranger alert live there
    kind, room = item["kind"], item.get("room")
    record = link.load_rooms(queue, name)
    accepted = record["rooms"].get(_key(room))
    if kind == chat.JOINED:
        if str(item.get("by")) != str(bridge.get("user")):
            _alert(queue, name, f"room-{room}", f"someone other than the paired person added the {name} bot to the "
                                                f"group {item.get('title') or room}; it is not used")
            return
        other = owner_elsewhere(queue, name, room)
        if other is not None:
            _alert(queue, name, f"room-{room}", f"the group {item.get('title') or room} already reaches this machine "
                                                f"through the {other} bridge; the {name} bot is not used there")
            return
        def accept(state: dict) -> None:
            entry = state["rooms"].get(_key(room)) or {"id": room, "since": time.time()}
            entry.update(title=item.get("title"), forum=bool(item.get("forum")), admin=bool(item.get("admin")))
            state["rooms"][_key(room)] = entry
        _update(queue, name, accept)
        return
    if accepted is None:
        if kind == chat.MESSAGE:
            bridge_sync._stranger(queue, name, room, "a group the paired person did not add it to wrote to")
        return
    if kind == chat.LEFT:
        def forget(state: dict) -> None:
            state["rooms"].pop(_key(room), None)
            state["machines"] = {k: v for k, v in state["machines"].items() if v.get("room") != room}
            state["topics"] = {k: v for k, v in state["topics"].items() if v.get("room") != room}
        _update(queue, name, forget)
        return
    if kind == chat.MOVED:
        new = item.get("new_room")
        def move(state: dict) -> None:
            entry = state["rooms"].pop(_key(room), None)
            if entry is not None:
                state["rooms"][_key(new)] = dict(entry, id=new)
            for value in list(state["machines"].values()) + list(state["topics"].values()):
                if value.get("room") == room:
                    value["room"] = new
            state["topics"] = {_key(v["room"], v.get("topic")): v for v in state["topics"].values()}
        _update(queue, name, move)
        return
    if kind == chat.MEMBER_JOINED:
        if str(item.get("by")) != str(bridge.get("user")):
            # Not one of the person's bots: never greeted, and a greeting from it is refused.
            _update(queue, name, lambda state: state["strangers"].update(
                {str(other.get("id")): time.time() for other in item.get("bots") or []}))
            _alert(queue, name, f"strangers-{room}", f"someone other than the paired person added a bot to the group "
                                                     f"{accepted.get('title') or room}; it is ignored")
            return
        node, own = identity(queue)
        for other in item.get("bots") or []:
            if other.get("name"):
                post(queue, name, bot, room, chat.hello_text(bot.address(str(other["name"])), node, own,
                                                             float(accepted["since"])))
        return
    if kind == chat.MEMBER_LEFT:
        _update(queue, name, lambda state: state["machines"].pop(str(item.get("bot")), None))
        return
    if kind == chat.TOPIC_CREATED:
        if str(item.get("sender")) == me:
            return  # made for a session here; bound when it was made
        # Another machine's bot made it for one of its sessions, or the person made one nobody has yet.
        person = str(item.get("sender")) == str(bridge.get("user"))
        _update(queue, name, lambda state: state["topics"].setdefault(
            _key(room, item.get("topic")), {"room": room, "topic": item.get("topic"), "title": item.get("title"),
                                            **({"unassigned": True} if person else {"elsewhere": str(item.get("sender"))})}))
        return
    if kind in (chat.TOPIC_CLOSED, chat.TOPIC_REOPENED):  # closed: its session writes in General until it reopens
        closed = kind == chat.TOPIC_CLOSED
        _update(queue, name, lambda state: state["topics"].get(_key(room, item.get("topic")), {}).update(closed=closed))
        return
    if kind != chat.MESSAGE:
        return
    if bool(item.get("forum")) != bool(accepted.get("forum")):  # topics turned on or off since the bot joined
        _update(queue, name, lambda state: state["rooms"].get(_key(room), {}).update(forum=bool(item.get("forum"))))
        accepted = dict(accepted, forum=bool(item.get("forum")))
    if item.get("sender_bot"):
        _from_bot(queue, name, bot, me, record, accepted, item)
    elif item.get("sender") == bridge.get("user"):
        _from_person(queue, name, bot, me, bridge, record, accepted, item)
    # anyone else in the room: the documentation says the room holds only the person and their bots


def _from_person(queue: Path, name: str, bot, me: str, bridge: Mapping[str, object], record: dict, accepted: dict,
                 item: Mapping[str, object]) -> None:
    from . import bridge_sync
    room, topic = item["room"], item.get("topic")
    where = {"room": room, "topic": topic}
    if topic is not None:
        binding = record["topics"].get(_key(room, topic)) or {}
        if binding.get("session"):
            bridge_sync.spool(queue, name, bot, me, item, session=binding["session"], **where)
            return
        if not binding.get("unassigned") or not owns_general(queue, name, room):
            # Another machine's topic, one this machine never saw made (it may be another machine's), or this
            # machine does not answer for unassigned ones.
            return
        title = binding.get("title") or item.get("topic_title") or topic
        bridge_sync.spool(queue, name, bot, me, item, note=f"Unassigned topic: #{title} (topic {topic}). To give it to "
                                                           f"a session here: reins bridge assign --topic={room}:{topic} "
                                                           f"--bridge {name} SESSION", **where)
        return
    if accepted.get("forum"):
        if owns_general(queue, name, room):
            bridge_sync.spool(queue, name, bot, me, item, **where)
        return
    if item.get("addressed"):  # a plain group: what the person points at this bot
        bridge_sync.spool(queue, name, bot, me, item, **where)


def _relay_file(queue: Path, name: str, bot, me: str, item: Mapping[str, object]) -> Optional[dict[str, object]]:
    """A relay too long for one message comes as a file; its text, parsed."""
    from . import bridge_sync
    entry = next((entry for entry in item.get("files") or [] if entry.get("name") == bridge_sync.RELAY_FILE), None)
    if entry is None:
        return None
    target = link.attachments_dir(queue, name) / f"in-{me}-{item['update']}" / bridge_sync.RELAY_FILE
    try:
        if not target.is_file():
            bot.download(str(entry["ref"]), target)
        return chat.parse_relay(target.read_text(encoding="utf-8"))
    except (chat.ChatError, UnicodeDecodeError) as exc:
        if isinstance(exc, chat.ChatError) and not exc.permanent:
            raise
        _alert(queue, name, f"relay-{item['update']}", f"a long message from another machine could not be read: {exc}")
        return None


MACHINES_KEPT = 50  # machines one bridge remembers


def _refuse_hello(queue: Path, record: dict, sender: str, hello: Mapping[str, object]) -> Optional[str]:
    """Why a greeting is not taken, or None. A bot keeps the machine it first named; a stranger's bot is not met."""
    if sender in record["strangers"]:
        return "someone other than the paired person added that bot"
    known = record["machines"].get(sender)
    if known is not None and known.get("node") != hello["node"]:
        return "that bot already spoke for another machine; remove it from the group and add it again"
    alias = linkwire.alias_from(str(hello["name"]))
    peer = link.load_peer(queue, alias)
    if (peer is not None and peer.get("node") != hello["node"]) or link.load_bridge(queue, alias) is not None:
        return f"its machine calls itself {alias}, already the name of a paired machine or bridge here"
    if known is None and len(record["machines"]) >= MACHINES_KEPT:
        return f"this bridge already knows {MACHINES_KEPT} machines"
    return None


def post(queue: Path, name: str, bot, room: object, text: str, reply_to: object = None) -> None:
    """A greeting: sent if it can be. A room where the bot may not write only leaves an alert."""
    try:
        bot.send(room, text, reply_to)
    except chat.ChatError as exc:
        if not exc.permanent:
            raise
        _alert(queue, name, f"post-{room}", f"the {name} bot cannot write in the group {room}: {exc}")


def _from_bot(queue: Path, name: str, bot, me: str, record: dict, accepted: dict, item: Mapping[str, object]) -> None:
    if not item.get("addressed"):
        # Another machine's secretary gave a topic the person made to one of its sessions: its bot says so there.
        from . import bridge_sync
        key, sender = _key(item["room"], item.get("topic")), str(item.get("sender"))
        if item.get("topic") is not None and (record["topics"].get(key) or {}).get("unassigned") \
                and (record["machines"].get(sender) or {}).get("room") == item["room"] \
                and str(item.get("text") or "").startswith(bridge_sync.ANNOUNCE.split("{")[0]):
            _update(queue, name, lambda state: state["topics"].get(key, {}).update(elsewhere=sender, unassigned=False))
        return
    room, text, sender = item["room"], str(item.get("text") or ""), str(item.get("sender"))
    hello = chat.parse_hello(text)
    if hello is not None:
        node, own = identity(queue)
        if hello["node"] == node:
            return  # another bridge of this machine
        refusal = _refuse_hello(queue, record, sender, hello)
        if refusal is not None:
            _alert(queue, name, f"hello-{sender}", f"a greeting from @{item.get('sender_name')} was refused: {refusal}")
            return
        def meet(state: dict) -> None:
            state["machines"][sender] = {"bot": item.get("sender_name"), "node": hello["node"],
                                         "name": linkwire.alias_from(str(hello["name"])), "since": hello["since"],
                                         "room": room, "at": time.time()}
        _update(queue, name, meet)
        if str(item.get("reply_to_sender")) != me:  # answer a greeting once; an answer is not answered again
            post(queue, name, bot, room, chat.hello_text(bot.address(str(item.get("sender_name"))), node, own,
                                                         float(accepted["since"])), item.get("message_id"))
        return
    machine = record["machines"].get(sender)
    message = chat.parse_relay(text)
    if message is None and machine is not None:
        message = _relay_file(queue, name, bot, me, item)
    if message is None:
        return
    if machine is None:
        _alert(queue, name, f"bot-{sender}", f"a bot this machine has not met in the room (@{item.get('sender_name')}) "
                                             "sent it a message; it was not delivered")
        return
    entry = {"kind": "relay", "bot": me, "update_id": item["update"], "room": room, "topic": item.get("topic"),
             "message_id": item.get("message_id"), "node": machine["node"], "machine": machine["name"],
             "from_bot": machine.get("bot"), "message": message}
    link.spool_write(link.inbound(queue, name), f"u-{item['update']}.json",
                     json.dumps(entry, ensure_ascii=False).encode("utf-8"))
