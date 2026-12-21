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

from ..core import linkwire, messages as rules, results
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
        return link.node_id(queue), link.node_name(queue)
    finally:
        queue_store.release_owner_lock(guard, remove=False)


def room_machines(queue: Path) -> list[tuple[str, str, dict]]:
    """(bridge_name, bot_id, machine) for every machine met in an active room of a paired bridge."""
    found: list[tuple[str, str, dict]] = []
    for bridge in link.bridges(queue):
        if bridge.get("chat") is None:
            continue
        bridge_name = str(bridge["name"])
        state = link.load_rooms(queue, bridge_name)
        for bot_id, machine in state["machines"].items():
            if _key(machine.get("room")) in state["rooms"] and isinstance(machine.get("node"), str):
                found.append((bridge_name, str(bot_id), machine))
    return found


def name_nodes(queue: Path, machine_name: str) -> list[dict]:
    """Distinct nodes met in active rooms that advertise ``machine_name``."""
    seen: dict[str, dict] = {}
    for _, _, machine in room_machines(queue):
        if machine.get("name") == machine_name:
            seen.setdefault(str(machine["node"]), machine)
    return list(seen.values())


def _route_entry(bridge_name: str, bot_id: str, machine: Mapping[str, object]) -> dict[str, object]:
    return {"bridge": bridge_name, "room": machine["room"], "bot": machine.get("bot"), "bot_id": bot_id,
            "node": str(machine["node"]), "name": machine.get("name")}


def resolve_machine(queue: Path, alias: str, *, node: Optional[str] = None) -> Optional[dict[str, object]]:
    """Resolve one room machine route: exact ``node``, else exact node id, machine name, or bot username.

    Refuses with ``ambiguous_peer`` when several distinct nodes share the same machine name (e.g. containers
    on one host), instead of silently picking the first one.
    """
    entries = room_machines(queue)
    if node is not None:
        for bridge_name, bot_id, machine in entries:
            if machine.get("node") == node:
                return _route_entry(bridge_name, bot_id, machine)
        return None
    for bridge_name, bot_id, machine in entries:
        if machine.get("node") == alias:
            return _route_entry(bridge_name, bot_id, machine)
    by_name: dict[str, dict[str, object]] = {}
    for bridge_name, bot_id, machine in entries:
        if machine.get("name") == alias:
            by_name.setdefault(str(machine["node"]), _route_entry(bridge_name, bot_id, machine))
    if len(by_name) == 1:
        return next(iter(by_name.values()))
    if len(by_name) > 1:
        options = ", ".join(
            f"{item['node']} (@{item['bot']})" if item.get("bot") else str(item["node"])
            for item in by_name.values())
        sample = next(iter(by_name.values()))
        bot_sample = next((item for item in by_name.values()
                           if isinstance(item.get("bot"), str) and item["bot"]), None)
        bot_hint = (f" or bot name (e.g. NAME@{str(bot_sample['bot']).lower()})"
                    if bot_sample is not None else "")
        raise rules.Refused(
            "ambiguous_peer",
            f"several machines in your groups are named {alias}: {options}. "
            f"Address one by node id (e.g. NAME@{sample['node']}){bot_hint}, "
            "or set a unique `name:` in each node's link/config.yaml. Nothing was sent.")
    lowered = alias.lower()
    by_bot: dict[str, dict[str, object]] = {}
    for bridge_name, bot_id, machine in entries:
        if str(machine.get("bot") or "").lower() == lowered:
            by_bot.setdefault(str(machine["node"]), _route_entry(bridge_name, bot_id, machine))
    if len(by_bot) == 1:
        return next(iter(by_bot.values()))
    if len(by_bot) > 1:
        options = ", ".join(str(item["node"]) for item in by_bot.values())
        raise rules.Refused("ambiguous_peer", f"several nodes use bot @{alias}: {options}. "
                                              "Address one by node id. Nothing was sent.")
    return None


def machine_alias(queue: Path, node: str, machine_name: object, bot_name: object = None) -> str:
    """The local peer alias for an unpaired room machine: its name when unique, else its node id."""
    alias = rules.validate_name(machine_name)
    clash = link.load_peer(queue, alias) or link.load_bridge(queue, alias)
    if clash is not None:
        raise rules.Refused("identity_mismatch", f"a machine in the room calls itself {alias}, which is already "
                                                 "the name of a pairing or bridge here")
    if len(name_nodes(queue, alias)) > 1:
        if linkwire.is_node_id(node) and link.load_peer(queue, node) is None and link.load_bridge(queue, node) is None:
            return node
        if isinstance(bot_name, str) and bot_name:
            candidate = linkwire.alias_from(bot_name)
            if link.load_peer(queue, candidate) is None and link.load_bridge(queue, candidate) is None:
                return candidate
    return alias


def owner_elsewhere(queue: Path, name: str, room: object) -> Optional[str]:
    """The bridge through which this machine already has ``room``, when it is another one: the room's main bot.
    Every other bot of this machine there is an extra one (section 23)."""
    for other in link.bridges(queue):
        other_name = str(other.get("name"))
        entry = link.load_rooms(queue, other_name)["rooms"].get(_key(room))
        if other_name != name and entry is not None and not entry.get("extra_of"):
            return other_name
    return None


def is_extra(entry: Optional[Mapping[str, object]]) -> bool:
    """A room a bridge is in as an extra bot of this machine: the room's records live with its main bridge."""
    return bool(entry and entry.get("extra_of"))


def main_bridge(queue: Path, room: object) -> Optional[str]:
    """The bridge through which this machine took ``room``: its machines, topics and General are kept there."""
    for bridge in link.bridges(queue):
        entry = link.load_rooms(queue, str(bridge.get("name")))["rooms"].get(_key(room))
        if entry is not None and not entry.get("extra_of"):
            return str(bridge.get("name"))
    return None


def home(queue: Path, name: str, room: object) -> str:
    """Where ``room``'s records are kept for the bridge ``name``: its own, or its main bridge's for an extra bot."""
    entry = link.load_rooms(queue, name)["rooms"].get(_key(room))
    if is_extra(entry):
        main = main_bridge(queue, room)
        if main is not None:
            return main
    return name


def own_bots(queue: Path) -> dict[str, str]:
    """This machine's bots, by their Telegram id: the bridge each belongs to."""
    return {str(bridge.get("bot_id")): str(bridge.get("name")) for bridge in link.bridges(queue)
            if bridge.get("bot_id") is not None}


def extra_bots(queue: Path, room: object) -> list[dict[str, object]]:
    """This machine's extra bots in ``room``: {bridge, bot, session} each."""
    found = []
    for bridge in link.bridges(queue):
        name = str(bridge.get("name"))
        if is_extra(link.load_rooms(queue, name)["rooms"].get(_key(room))):
            found.append({"bridge": name, "bot": bridge.get("bot"), "session": bridge.get("to")})
    return found


def speaker(queue: Path, room: object, session: Optional[str]) -> Optional[str]:
    """The bridge that writes for ``session`` in ``room``: the session's own bot when it is there, else the room's
    main bot; None when no bot of this machine is in the room."""
    if session:
        for bridge in link.bridges(queue):
            name = str(bridge.get("name"))
            entry = link.load_rooms(queue, name)["rooms"].get(_key(room))
            if bridge.get("to") == session and bridge.get("chat") is not None and entry is not None \
                    and (not is_extra(entry) or not entry.get("forum") or entry.get("admin")
                         or _has_topic(queue, room, session)):
                return name  # an extra bot without admin rights cannot make its session's topic, only write in it
    return main_bridge(queue, room)


def _has_topic(queue: Path, room: object, session: str) -> bool:
    main = main_bridge(queue, room)
    topics = link.load_rooms(queue, main)["topics"].values() if main else []
    return any(topic.get("room") == room and topic.get("session") == session and not topic.get("closed")
               for topic in topics)


def responder(queue: Path, main: str, room: object, topic: object) -> str:
    """Which bridge here takes what is said in a topic: the bridge of the session the topic belongs to, when that
    bot is in the room as an extra one; the main bridge otherwise (General and unassigned topics included)."""
    if topic is None:
        return main
    session = (link.load_rooms(queue, main)["topics"].get(_key(room, topic)) or {}).get("session")
    if not session:
        return main
    for bridge in link.bridges(queue):
        name = str(bridge.get("name"))
        if bridge.get("to") == session and name != main \
                and is_extra(link.load_rooms(queue, name)["rooms"].get(_key(room))):
            return name
    return main


def owns_general(queue: Path, name: str, room: object, node: Optional[str] = None) -> bool:
    """Whether this machine answers the person in the room's General: the machine that accepted it first.
    ``node``: this machine's, when the caller already holds the link lock. Only the room's main bridge answers."""
    record = link.load_rooms(queue, name)
    mine = record["rooms"].get(_key(room))
    if mine is None or is_extra(mine):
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
        if other is not None and str((link.load_bridge(queue, other) or {}).get("user")) != str(bridge.get("user")):
            _alert(queue, name, f"room-{room}", f"the group {item.get('title') or room} already reaches this machine "
                                                f"through the {other} bridge, paired with someone else; the {name} "
                                                "bot is not used there")
            return
        def accept(state: dict) -> None:
            nonlocal other
            other = owner_elsewhere(queue, name, room)  # again under the lock: two bots added at once
            entry = state["rooms"].get(_key(room)) or {"id": room, "since": time.time()}
            entry.update(title=item.get("title"), forum=bool(item.get("forum")), admin=bool(item.get("admin")))
            if other is not None:  # an extra bot: its session speaks through it, the main bot stays the machine's
                entry["extra_of"] = other
            else:
                entry.pop("extra_of", None)
            state["rooms"][_key(room)] = entry
        _update(queue, name, accept)
        if other is not None:
            announce_bots(queue, room)  # tell the other machines this bot is this machine's, not a new machine
        else:
            discover(queue, name, bot, room)  # the bots already there never see this one join
        return
    if accepted is None:
        if kind == chat.MESSAGE:
            bridge_sync._stranger(queue, name, room, "a group the paired person did not add it to wrote to")
        return
    if is_extra(accepted):
        _as_extra(queue, name, bot, me, bridge, accepted, item)
        return
    if kind == chat.LEFT:
        def forget(state: dict) -> None:
            state["rooms"].pop(_key(room), None)
            state["machines"] = {k: v for k, v in state["machines"].items() if v.get("room") != room}
            state["topics"] = {k: v for k, v in state["topics"].items() if v.get("room") != room}
        _update(queue, name, forget)
        promote(queue, name, room)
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
        own = own_bots(queue)
        for other in item.get("bots") or []:
            if other.get("name") and str(other.get("id")) not in own:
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
        if str(item.get("sender")) == me or str(item.get("sender")) in own_bots(queue):
            return  # made for a session here, by this machine's bot or an extra one; bound when it was made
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
    if str(item.get("sender")) in own_bots(queue):
        return  # another bot of this machine: its sessions are here already
    person = item.get("sender") == bridge.get("user")
    known = person or machine_of(record, item) is not None
    if known and resources.is_resource(item):
        resources.receive(queue, name, bot, me, accepted, item, person=person)
        return
    if item.get("sender_bot"):
        _from_bot(queue, name, bot, me, bridge, record, accepted, item)
    elif person:
        discover(queue, name, bot, room)  # at most once an hour: bots that never spoke are greeted too
        if resources.approve(queue, name, accepted, item) or group_pairing.answer(queue, name, bot, me, bridge, item):
            return
        if responder(queue, name, room, item.get("topic")) != name:
            return  # the topic's session has its own bot in the room: that bridge takes it (section 23)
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
    bots |= {str(extra) for machine in record["machines"].values() if machine.get("room") == room
             for extra in machine.get("bots") or []}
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
        label = str(machine.get("name") or "")
        if label and len(name_nodes(queue, label)) > 1 and machine.get("node"):
            label = f"{label}, {machine.get('node')}"
        parts.append(f"@{machine.get('bot')} ({label}) wrote; reins reply answers it in the group")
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


ROOM_FEATURES = ("receipt",)


def hello(queue: Path, bot, room: object, address: str, accepted: Mapping[str, object]) -> str:
    """This machine's greeting for ``address`` (a bot, or everyone): who it is and the resources it holds."""
    node, own = identity(queue)
    return chat.hello_text(address, node, own, float(accepted["since"]), resources.held(queue, room),
                           [str(extra["bot"]) for extra in extra_bots(queue, room) if extra.get("bot")],
                           list(ROOM_FEATURES))


def supports_feature(queue: Path, bridge_name: str, node: str, feature: str) -> bool:
    """Whether ``node`` advertised ``feature`` in its greeting in ``bridge_name``'s rooms."""
    state = link.load_rooms(queue, bridge_name)
    return any(machine.get("node") == node and feature in (machine.get("features") or [])
               for machine in state["machines"].values())


def greet(queue: Path, name: str, bot, room: object, bot_name: str, accepted: Mapping[str, object],
          reply_to: object = None) -> None:
    post(queue, name, bot, room, hello(queue, bot, room, bot.address(bot_name), accepted), reply_to)


def _heal(queue: Path, name: str, bot, record: dict, accepted: Mapping[str, object],
          item: Mapping[str, object]) -> None:
    """A bot that speaks in the room but was never met: its greeting, or this one, went missing. Greet it, at
    most once an hour (section 18); its answer makes the two machines known to each other."""
    sender = str(item.get("sender"))
    if machine_of(record, item) is not None or sender in record["strangers"] or not item.get("sender_name"):
        return
    last = record["greeted"].get(sender)
    if isinstance(last, (int, float)) and time.time() - last < GREET_EVERY:
        return
    _update(queue, name, lambda state: state["greeted"].update({sender: time.time()}))
    greet(queue, name, bot, item["room"], str(item["sender_name"]), accepted)


def discover(queue: Path, name: str, bot, room: object, *, force: bool = False) -> int:
    """Greet the room's bots this machine has not met, found among its administrators (section 25); how many.

    A bot never sees the bots added before it join, and _heal greets only a bot that speaks: without this, two
    machines whose bots never saw each other join would each wait for the other forever. At most once an hour
    per room, and each bot is greeted once, unless ``force`` (`reins group sync`); best effort, never an error."""
    admins = getattr(bot, "admins", None)
    record = link.load_rooms(queue, name)
    entry = record["rooms"].get(_key(room))
    if admins is None or entry is None or is_extra(entry):
        return 0
    now = time.time()
    last = entry.get("discovered")
    if not force and isinstance(last, (int, float)) and now - last < GREET_EVERY:
        return 0
    _update(queue, name, lambda state: state["rooms"].get(_key(room), {}).update(discovered=now))
    own = own_bots(queue)
    count = 0
    try:
        for member in admins(room):
            sender, username = str(member.get("id")), member.get("name")
            if not member.get("bot") or not username or sender in own or sender in record["strangers"] \
                    or machine_of(record, {"sender": sender, "sender_name": username, "room": room}) is not None:
                continue
            if not force and sender in record["greeted"]:
                continue  # greeted once already: a bot that is no machine's (a moderation bot) is not asked hourly
            _update(queue, name, lambda state, sender=sender: state["greeted"].update({sender: now}))
            greet(queue, name, bot, room, str(username), entry)
            count += 1
    except chat.ChatError:
        pass  # a room where it may not list the administrators, or Telegram unreachable: the next try is in an hour
    return count


UNHEARD_AFTER = 60.0  # a greeted bot that writes to this one this much later never got the greeting
UNHEARD_EVERY = 86400.0  # how often the room is told about one such bot


def _unheard(queue: Path, name: str, bot, me: str, accepted: Mapping[str, object], item: Mapping[str, object],
             greeted: object) -> None:
    """A bot this one greeted writes to it as if it never heard the greeting: it most likely cannot see what
    other bots write. Tell the person in the room, once a day; no bot reads it."""
    sender, room = str(item.get("sender")), item["room"]
    now = time.time()
    if not isinstance(greeted, (int, float)) or now - greeted < UNHEARD_AFTER:
        return
    told = (accepted.get("unheard") or {}).get(sender)
    if isinstance(told, (int, float)) and now - told < UNHEARD_EVERY:
        return
    _update(queue, name, lambda state: state["rooms"].get(_key(room), {}).setdefault("unheard", {}).update(
        {sender: now}))
    other, own = item.get("sender_name"), (link.load_bridge(queue, name) or {}).get("bot") or me
    _alert(queue, name, f"unheard-{sender}", f"@{other} writes to the {name} bot but never answered its greeting: it "
                                              "probably cannot see bots' messages (Bot-to-Bot Communication Mode)")
    # No @ before either bot: a bot that does hear bots must not take this for words addressed to it.
    post(queue, name, bot, room,
         f"{other} does not seem to hear other bots: it wrote to {own} but never answered its greeting, so the "
         f"two machines cannot meet. In BotFather open {other} > Bot Settings and turn on Bot-to-Bot "
         f"Communication Mode (every bot in this group needs it), then run `reins group sync` on either machine. "
         "If it is already on, look at that machine's `reins bridge list` and alerts.")


def _announced(queue: Path, name: str, record: dict, item: Mapping[str, object]) -> None:
    """Another machine says a topic is now its session's: the latest such note decides (section 19)."""
    from . import bridge_sync
    room, topic, sender = item["room"], item.get("topic"), str(item.get("sender"))
    machine = machine_of(record, item) or {}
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
        taken = {str(machine.get("bot") or "").lower() for key, machine in record["machines"].items() if key != sender}
        taken |= {str(extra) for key, machine in record["machines"].items() if key != sender
                  for extra in machine.get("bots") or []}
        taken |= {str(own.get("bot") or "").lower() for own in link.bridges(queue)}
        hello_record["bots"] = [extra for extra in hello_record["bots"] if extra not in taken]
        def meet(state: dict) -> None:
            state["machines"][sender] = {"bot": item.get("sender_name"), "node": hello_record["node"],
                                         "name": linkwire.alias_from(str(hello_record["name"])),
                                         "since": hello_record["since"], "room": room, "at": time.time(),
                                         "bots": hello_record["bots"],
                                         **({"features": hello_record["features"]} if hello_record.get("features") else {})}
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
    receipt = chat.parse_receipt(text)
    if receipt is not None:
        if machine is not None and machine.get("room") == room:
            entry = {"kind": "relay_receipt", "bot": me, "update_id": item["update"], "room": room,
                     "node": machine["node"], "machine": machine["name"], "receipt": receipt}
            link.spool_write(link.inbound(queue, name), f"u-{item['update']}.json",
                             json.dumps(entry, ensure_ascii=False).encode("utf-8"))
        return
    message = chat.parse_relay(text)
    if message is None and machine is not None:
        message = _relay_file(queue, name, bot, me, item)
    if machine is None and machine_of(record, item) is None:
        _alert(queue, name, f"bot-{sender}", f"a bot this machine has not met in the room (@{item.get('sender_name')}) "
                                             "wrote to it; it was not delivered. It is greeted, so the next one is")
        _unheard(queue, name, bot, me, accepted, item, record["greeted"].get(sender))
        return
    if machine is None:
        if message is not None:
            return  # relays come from a machine's main bot only
        machine = machine_of(record, item)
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


def machine_of(record: Mapping[str, dict], item: Mapping[str, object]) -> Optional[dict]:
    """The machine a bot in the room speaks for: one this bridge met, by its main bot or by an extra bot that
    machine named in its greeting (section 23). None for a bot not met."""
    machine = record["machines"].get(str(item.get("sender")))
    if machine is not None:
        return machine
    name = str(item.get("sender_name") or "").lower()
    if not name:
        return None
    return next((machine for machine in record["machines"].values()
                 if machine.get("room") == item.get("room") and name in (machine.get("bots") or [])), None)


def _addressed_to(item: Mapping[str, object], bridge: Mapping[str, object]) -> bool:
    """Whether a message @s, or answers, the bot of ``bridge``."""
    return (str(bridge.get("bot") or "").lower() in (item.get("mentions") or [])
            or str(item.get("reply_to_sender")) == str(bridge.get("bot_id")))


def _as_extra(queue: Path, name: str, bot, me: str, bridge: Mapping[str, object], accepted: Mapping[str, object],
              item: Mapping[str, object]) -> None:
    """An extra bot of this machine in a room (section 23). It takes only what is said in the topic of its own
    session: the person's words, and another machine's bot @ing it. Everything else is the main bridge's."""
    from . import bridge_sync
    kind, room = item["kind"], item.get("room")
    if kind == chat.LEFT:
        _update(queue, name, lambda state: state["rooms"].pop(_key(room), None))
        announce_bots(queue, room)  # the other machines forget it
        return  # its session speaks through the main bot again
    if kind == chat.MOVED:
        new = item.get("new_room")
        def move(state: dict) -> None:
            entry = state["rooms"].pop(_key(room), None)
            if entry is not None:
                state["rooms"][_key(new)] = dict(entry, id=new)
        _update(queue, name, move)
        return
    main = main_bridge(queue, room)
    topic = item.get("topic")
    if kind != chat.MESSAGE or main is None or topic is None or responder(queue, main, room, topic) != name:
        return
    if str(item.get("sender")) in own_bots(queue):
        return
    record = link.load_rooms(queue, main)
    binding = record["topics"].get(_key(room, topic)) or {}
    where = {"room": room, "topic": topic, "session": binding.get("session")}
    if item.get("sender") == bridge.get("user"):
        if resources.is_resource(item):
            return  # the main bridge keeps the group's resources
        pointers = resources.pointers(queue, room, topic)
        bridge_sync.spool(queue, name, bot, me, item, **where, **({"note": pointers} if pointers else {}))
        return
    text = str(item.get("text") or "")
    if not item.get("sender_bot") or not item.get("addressed") or chat.parse_hello(text) is not None \
            or chat.parse_relay(text) is not None or chat.parse_receipt(text) is not None:
        return
    machine = machine_of(record, item)
    if machine is None or _addressed_to(item, link.load_bridge(queue, main) or {}):
        return  # a bot not met, or one @ing the main bot too: the main bridge takes it
    accepted_main = record["rooms"].get(_key(room)) or accepted
    bridge_sync.spool(queue, name, bot, me, item, **where, note=_where_note(queue, accepted_main, binding, item, machine),
                      from_bot={"bot": machine.get("bot"), "machine": machine.get("name"), "node": machine.get("node")})


def announce_bots(queue: Path, room: object) -> None:
    """Greet everyone in ``room`` through its main bot, naming this machine's extra bots there now (section 23)."""
    main = main_bridge(queue, room)
    accepted = link.load_rooms(queue, main)["rooms"].get(_key(room)) if main else None
    if accepted is None:
        return
    text = hello(queue, None, room, f"{chat.BROADCAST}hello from {identity(queue)[1]}", accepted)
    link.spool_write(link.outbox(queue, main), f"k-hello-{time.time_ns()}.json",
                     json.dumps({"kind": "notice", "room": room, "text": text}).encode("utf-8"))


def promote(queue: Path, gone: str, room: object) -> None:
    """The main bot of ``room`` left (or its bridge went): the oldest extra bot there becomes the main one, so the
    machine keeps General and its sessions keep a voice. What the old one knew of the room is gone; greetings
    rebuild it (section 18)."""
    extras = []
    for bridge in link.bridges(queue):
        name = str(bridge.get("name"))
        entry = link.load_rooms(queue, name)["rooms"].get(_key(room))
        if name != gone and is_extra(entry) and entry.get("extra_of") == gone:
            extras.append((float(entry.get("since") or 0), name))
    if not extras:
        return
    extras.sort()
    new_main = extras[0][1]
    _update(queue, new_main, lambda state: state["rooms"][_key(room)].pop("extra_of", None))
    for _, name in extras[1:]:
        _update(queue, name, lambda state: state["rooms"][_key(room)].update(extra_of=new_main))
    announce_bots(queue, room)
