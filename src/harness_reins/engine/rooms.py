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
from . import chat, group_pairing, resources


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
        for other in item.get("bots") or []:
            if other.get("name"):
                greet(queue, name, bot, room, str(other["name"]), accepted)
        return
    if kind == chat.MEMBER_LEFT:
        _update(queue, name, lambda state: state["machines"].pop(str(item.get("bot")), None))
        return
    if kind == chat.TOPIC_CREATED:
        if str(item.get("title") or "") == resources.TOPIC_TITLE:  # where the room's resources live (section 20)
            _update(queue, name, lambda state: state["rooms"].get(_key(room), {}).setdefault("resources_topic",
                                                                                              item.get("topic")))
            return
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
    changed = {key: value for key, value in (("forum", bool(item.get("forum"))), ("title", item.get("title")))
               if value is not None and value != accepted.get(key)}  # topics turned on or off, a new name
    if changed:
        _update(queue, name, lambda state: state["rooms"].get(_key(room), {}).update(changed))
        accepted = dict(accepted, **changed)
    person = item.get("sender") == bridge.get("user")
    known = person or str(item.get("sender")) in record["machines"]
    if known and resources.is_resource(item):
        resources.receive(queue, name, bot, me, accepted, item, person=person)
        return
    if item.get("sender_bot"):
        _from_bot(queue, name, bot, me, bridge, record, accepted, item)
    elif person:
        if resources.approve(queue, name, accepted, item) or group_pairing.answer(queue, name, bot, me, bridge, item):
            return
        _from_person(queue, name, bot, me, bridge, record, accepted, item)
    # anyone else in the room: the documentation says the room holds only the person and their bots


def _from_person(queue: Path, name: str, bot, me: str, bridge: Mapping[str, object], record: dict, accepted: dict,
                 item: Mapping[str, object]) -> None:
    from . import bridge_sync
    room, topic = item["room"], item.get("topic")
    where = {"room": room, "topic": topic}
    binding = (record["topics"].get(_key(room, topic)) or {}) if topic is not None else {}
    pointers = resources.pointers(queue, room, topic)
    if binding.get("session"):
        bridge_sync.spool(queue, name, bot, me, item, session=binding["session"], **where,
                          **({"note": pointers} if pointers else {}))
        return
    if item.get("addressed"):  # @ this machine's bot anywhere, or an answer to it: its secretary (section 17)
        note = _where_note(queue, accepted, binding, item)
        bridge_sync.spool(queue, name, bot, me, item, **where, **({"note": note} if note else {}))
        return
    if _for_others(record, room, item):
        return  # it @s other machines' bots, or answers one: theirs to take
    if topic is not None:
        if not binding.get("unassigned") or not owns_general(queue, name, room):
            # Another machine's topic, one this machine never saw made (it may be another machine's), or this
            # machine does not answer for unassigned ones.
            return
        title = binding.get("title") or item.get("topic_title") or topic
        bridge_sync.spool(queue, name, bot, me, item, note=f"Unassigned topic: #{title} (topic {topic}). To give it to "
                                                           f"a session here: reins bridge assign --topic={room}:{topic} "
                                                           f"--bridge {name} SESSION", **where)
        return
    if accepted.get("forum") and owns_general(queue, name, room):
        bridge_sync.spool(queue, name, bot, me, item, **where, **({"note": pointers} if pointers else {}))
    # a plain group: only what is pointed at this bot, taken above


def _for_others(record: dict, room: object, item: Mapping[str, object]) -> bool:
    """Whether the person's message @s, or answers, a bot of another machine in the room."""
    bots = {str(machine.get("bot") or "").lower() for machine in record["machines"].values()
            if machine.get("room") == room}
    answered = str(item.get("reply_to_sender")) in {key for key, machine in record["machines"].items()
                                                     if machine.get("room") == room}
    return answered or bool(bots & set(item.get("mentions") or []))


def _where_note(queue: Path, accepted: Mapping[str, object], binding: Mapping[str, object],
                item: Mapping[str, object], machine: Optional[Mapping[str, object]] = None) -> str:
    """Where in the group a message was said, and by which machine's bot: a line before its text (section 17).
    The person's words in General or a plain group need none, unless the group has resources to point at."""
    topic = item.get("topic")
    parts = [f"In the group {accepted.get('title') or accepted.get('id')}"] if machine is not None or topic else []
    if topic is not None:
        parts.append(f"#{binding.get('title') or item.get('topic_title') or topic} (topic {topic})")
    if machine is not None:
        parts.append(f"@{machine.get('bot')} ({machine.get('name')}) wrote; reins reply answers it in the group")
    paths = resources.pointers(queue, item.get("room"), topic)
    return " · ".join(parts) + (". " if parts and paths else "") + paths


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
GREET_EVERY = 3600.0  # seconds between greetings to a bot this machine has not met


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


def hello(queue: Path, bot, room: object, address: str, accepted: Mapping[str, object]) -> str:
    """This machine's greeting for ``address`` (a bot, or everyone): who it is and the resources it holds."""
    node, own = identity(queue)
    return chat.hello_text(address, node, own, float(accepted["since"]), resources.held(queue, room))


def greet(queue: Path, name: str, bot, room: object, bot_name: str, accepted: Mapping[str, object],
          reply_to: object = None) -> None:
    post(queue, name, bot, room, hello(queue, bot, room, bot.address(bot_name), accepted), reply_to)


def _heal(queue: Path, name: str, bot, record: dict, accepted: Mapping[str, object],
          item: Mapping[str, object]) -> None:
    """A bot that speaks in the room but was never met: its greeting, or this one, went missing. Greet it, at
    most once an hour (section 18); its answer makes the two machines known to each other."""
    sender = str(item.get("sender"))
    if sender in record["machines"] or sender in record["strangers"] or not item.get("sender_name"):
        return
    last = record["greeted"].get(sender)
    if isinstance(last, (int, float)) and time.time() - last < GREET_EVERY:
        return
    _update(queue, name, lambda state: state["greeted"].update({sender: time.time()}))
    greet(queue, name, bot, item["room"], str(item["sender_name"]), accepted)


def _announced(queue: Path, name: str, record: dict, item: Mapping[str, object]) -> None:
    """Another machine says a topic is now its session's: the latest such note decides (section 19)."""
    from . import bridge_sync
    room, topic, sender = item["room"], item.get("topic"), str(item.get("sender"))
    machine = record["machines"].get(sender) or {}
    number = item.get("message_id")
    if topic is None or machine.get("room") != room or not isinstance(number, int) \
            or not str(item.get("text") or "").startswith(bridge_sync.ANNOUNCE.split("{")[0]):
        return
    lost: list[str] = []
    def take(state: dict) -> None:
        key = _key(room, topic)
        binding = state["topics"].get(key) or {}
        if number <= int(binding.get("announced") or 0):
            return  # an older note, read late
        if binding.get("session"):
            lost.append(str(binding["session"]))
        state["topics"][key] = {"room": room, "topic": topic, "title": binding.get("title") or item.get("topic_title"),
                                "elsewhere": sender, "announced": number, "at": time.time()}
    _update(queue, name, take)
    for session in lost:
        title = (link.load_rooms(queue, name)["topics"].get(_key(room, topic)) or {}).get("title") or topic
        bridge_sync.notice(queue, name, session, f"Topic #{title} went to {machine.get('name')}",
                           f"The topic #{title} of the group now belongs to a session on {machine.get('name')}, as "
                           "its bot announced there. What the person writes in it no longer reaches you; your next "
                           "message to the person makes you a new topic.")


def _from_bot(queue: Path, name: str, bot, me: str, bridge: Mapping[str, object], record: dict, accepted: dict,
              item: Mapping[str, object]) -> None:
    from . import bridge_sync
    room, text, sender = item["room"], str(item.get("text") or ""), str(item.get("sender"))
    hello_record = chat.parse_hello(text) if item.get("addressed") or chat.addressed_to_all(text) else None
    if hello_record is None:
        _heal(queue, name, bot, record, accepted, item)
    if not item.get("addressed") and hello_record is None:
        _announced(queue, name, record, item)
        return
    if hello_record is not None:
        node, _ = identity(queue)
        if hello_record["node"] == node:
            return  # another bridge of this machine
        refusal = _refuse_hello(queue, record, sender, hello_record)
        if refusal is not None:
            _alert(queue, name, f"hello-{sender}", f"a greeting from @{item.get('sender_name')} was refused: {refusal}")
            return
        def meet(state: dict) -> None:
            state["machines"][sender] = {"bot": item.get("sender_name"), "node": hello_record["node"],
                                         "name": linkwire.alias_from(str(hello_record["name"])),
                                         "since": hello_record["since"], "room": room, "at": time.time()}
            state["greeted"].pop(sender, None)
        _update(queue, name, meet)
        if str(item.get("reply_to_sender")) != me:  # answer a greeting once; an answer is not answered again
            greet(queue, name, bot, room, str(item.get("sender_name")), accepted, item.get("message_id"))
        if owns_general(queue, name, room):
            resources.offer(queue, name, room, hello_record["resources"])
        return
    machine = record["machines"].get(sender)
    if machine is not None and group_pairing.control(queue, name, bot, me, bridge, machine, item):
        return
    message = chat.parse_relay(text)
    if message is None and machine is not None:
        message = _relay_file(queue, name, bot, me, item)
    if machine is None:
        _alert(queue, name, f"bot-{sender}", f"a bot this machine has not met in the room (@{item.get('sender_name')}) "
                                             "wrote to it; it was not delivered. It is greeted, so the next one is")
        return
    if message is None:  # words for this machine, said in the group: a conversation (section 17)
        binding = (record["topics"].get(_key(room, item.get("topic"))) or {}) if item.get("topic") is not None else {}
        bridge_sync.spool(queue, name, bot, me, item, room=room, topic=item.get("topic"), session=binding.get("session"),
                          note=_where_note(queue, accepted, binding, item, machine),
                          from_bot={"bot": machine.get("bot"), "machine": machine.get("name"), "node": machine.get("node")})
        return
    entry = {"kind": "relay", "bot": me, "update_id": item["update"], "room": room, "topic": item.get("topic"),
             "message_id": item.get("message_id"), "node": machine["node"], "machine": machine["name"],
             "from_bot": machine.get("bot"), "message": message}
    link.spool_write(link.inbound(queue, name), f"u-{item['update']}.json",
                     json.dumps(entry, ensure_ascii=False).encode("utf-8"))
