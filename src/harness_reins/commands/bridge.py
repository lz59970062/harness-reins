"""reins bridge telegram, list and remove: a Telegram bot that reaches one session (docs/design/bridges.md).

Also the hidden ``_bridge-sync``, which the daemon keeps running for each bridge.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from ..core import linkwire, results
from ..core.messages import Refused
from ..store import layout

# The parser is built on every reins call; the engine is imported only when a bridge command runs.


def _queue(args: argparse.Namespace) -> Path:
    return layout.queue_dir(args).expanduser().absolute()


def telegram(args: argparse.Namespace) -> int:
    from ..engine import bridge_sync
    from ..engine import telegram as telegram_api
    from ..store import link
    from ..store import records as queue_store
    from .link import _daemon_note
    from .messages import _refused
    queue = _queue(args)
    try:
        name = linkwire.validate_alias(args.name)
        recipient = linkwire.validate_alias(args.recipient)
        if link.load_peer(queue, name) is not None:
            raise Refused("invalid_record", f"{name} already names a paired machine; choose another --name")
        if link.load_session(queue, args.to) is None:
            raise Refused("unknown_name", f"no session is named {args.to}; register it first with reins session register")
        token_file = Path(args.token_file).expanduser().absolute()
        bot = telegram_api.Telegram(bridge_sync.read_token({"token_file": str(token_file)}))
        bot_id, username = bot.me()
        if bot.webhook():
            raise Refused("invalid_record", f"@{username} has a webhook, and a webhook and Reins' polling cannot both "
                                            "receive; remove it (deleteWebhook) first")
    except Refused as error:
        return _refused(error)
    except telegram_api.TelegramError as error:
        print(f"reins: {telegram_api.diagnose(str(error))} ({error})", file=sys.stderr)
        return 2
    queue_store.ensure_daemon_dirs(queue)
    guard = link.lock(queue)
    try:
        earlier = link.load_bridge(queue, name)
        if earlier is not None and earlier.get("bot_id") is None and earlier.get("bot") == username:
            earlier = dict(earlier, bot_id=bot_id)  # made before bridges recorded the id: the same bot, adopted
        if earlier is not None and earlier.get("bot_id") != bot_id:
            # Another bot under the same name is not changed in place: its queue, cursor and pairing belong to
            # the old bot and the person paired with it.
            return _refused(Refused("already_paired", f"the {name} bridge uses @{earlier.get('bot')}. To use "
                                                      f"@{username} instead, first run: reins bridge remove {name}"))
        record = dict(earlier) if earlier is not None else {
            "schema": link.BRIDGE_SCHEMA, "name": name, "kind": "telegram", "chat": None, "user": None,
            "created_at": results.timestamp(time.time())}
        record.update(token_file=str(token_file), bot=username, bot_id=bot_id, to=args.to, **{"as": recipient},
                      wake=args.wake or (earlier or {}).get("wake") or "resume")
        code = None
        if record.get("chat") is None:
            code = bridge_sync.pairing_code()
            record.update(pair_hash=bridge_sync.code_hash(code), pair_expires=time.time() + bridge_sync.PAIRING_SECONDS)
        link.save_bridge(queue, record)
    finally:
        queue_store.release_owner_lock(guard, remove=False)
    print(f"Bridge {name}: the bot @{username} reaches the session {args.to}; you are {recipient}@{name} there.")
    if code:
        print(f"To pair, send the bot this in a private Telegram chat within {bridge_sync.PAIRING_SECONDS // 60} minutes:")
        print(f"  /pair {code}")
        print("Only that chat is listened to afterwards; anyone else writing to the bot is ignored.")
    else:
        print("Already paired with your chat; only the settings changed.")
    if record["wake"] == "never":
        print("Its messages never start a closed session; they wait until the session opens.")
    _daemon_note(queue)
    return 0


def list_bridges(args: argparse.Namespace) -> int:
    from ..engine import bridge_sync, link_sync, rooms
    from ..store import link
    queue = _queue(args)
    rows = []
    for bridge in link.bridges(queue):
        name = str(bridge["name"])
        status = link.load_status(queue, name)
        rows.append({"name": name, "kind": bridge.get("kind"), "bot": bridge.get("bot"), "to": bridge.get("to"),
                     "address": f"{bridge.get('as')}@{name}", "paired": bridge.get("chat") is not None,
                     "wake": bridge.get("wake"), "running": bridge_sync.running(queue, name),
                     "waiting_to_send": len(link.spool_files(link.outbox(queue, name))),
                     "last_ok": max((str(v) for k, v in status.items() if k.endswith("_ok_at")), default=None),
                     "problem": link_sync.problem(queue, name), **link.load_rooms(queue, name)})
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    if not rows:
        print("No bridges. Add one with: reins bridge telegram --token-file FILE --to SESSION")
        return 0
    for row in rows:
        print(f"{row['name']:<16} @{row['bot']} -> {row['to']}   you are {row['address']}")
        if not row["paired"]:
            print("    not paired yet: send the bot the /pair code; run reins bridge telegram again for a new one")
            continue
        print(f"    poller {'running' if row['running'] else 'not running'}; last contact {row['last_ok'] or 'never'}; "
              f"{row['waiting_to_send']} message(s) waiting to go; closed sessions "
              f"{'are not' if row['wake'] == 'never' else 'are'} started by its messages")
        if row["problem"]:
            print(f"    NOT GETTING THROUGH: {row['problem']}")
        for room in row["rooms"].values():
            if rooms.is_extra(room):
                print(f"    group {room.get('title') or room.get('id')}: an extra bot there; {row['to']} speaks "
                      f"through it, the rest goes through the {room.get('extra_of')} bridge")
                continue
            print(f"    group {room.get('title') or room.get('id')}{' (topics)' if room.get('forum') else ''}")
            for extra in rooms.extra_bots(queue, room.get("id")):
                print(f"      extra bot @{extra.get('bot')} -> {extra.get('session')}")
            room_machines = [machine for machine in row["machines"].values() if machine.get("room") == room.get("id")]
            for machine in room_machines:
                node = machine.get("node")
                mname = machine.get("name")
                dup = (" [duplicate name; address by node id or bot]"
                       if isinstance(mname, str) and len(rooms.name_nodes(queue, mname)) > 1 else "")
                print(f"      machine {mname} ({node}) through @{machine.get('bot')}{dup}")
            if not room_machines:
                print("      no other machine met here yet: bots greet each other when one joins, when you write in the "
                      "group, or on `reins group sync`; every bot needs Bot-to-Bot Communication Mode")
            for topic in row["topics"].values():
                if topic.get("room") == room.get("id"):
                    elsewhere = row["machines"].get(str(topic.get("elsewhere"))) or {}
                    owner = (f"{topic['session']} here" if topic.get("session") else
                             "not assigned yet" if topic.get("unassigned") else
                             f"a session on {elsewhere.get('name') or 'another machine'}")
                    print(f"      topic {topic.get('title') or topic.get('topic')} ({topic.get('topic')}) -> {owner}"
                          f"{', closed' if topic.get('closed') else ''}")
    return 0


def remove(args: argparse.Namespace) -> int:
    from ..engine import rooms
    from ..store import link
    from ..store import records as queue_store
    queue = _queue(args)
    kept: list[tuple[str, bytes, str]] = []  # group messages it had yet to say: another bot of this machine says them
    guard = link.lock(queue)
    try:
        if link.load_bridge(queue, args.name) is None:
            print(f"reins: no bridge is named {args.name}", file=sys.stderr)
            return 2
        own_rooms = list(link.load_rooms(queue, args.name)["rooms"].values())
        link.remove_bridge(queue, args.name)
        others = {str(entry.get("id")) for entry in own_rooms
                  if any(rooms._key(entry.get("id")) in link.load_rooms(queue, str(bridge.get("name")))["rooms"]
                         for bridge in link.bridges(queue))}  # rooms another bot of this machine is in
        moved = set()
        for path in link.spool_files(link.outbox(queue, args.name)):
            try:
                room = json.loads(path.read_text(encoding="utf-8")).get("room")
            except (OSError, ValueError, AttributeError):
                room = None
            if str(room) in others:
                kept.append((path.name, path.read_bytes(), str(room)))
                moved.add(path.stem)
            link.spool_remove(path)
        for record in link.all_sent(queue):
            if str(record["id"]) in moved:
                continue  # another bot of this machine in the group says it
            if args.name in (record["sent"].get("bridge"), record["sent"].get("via")) \
                    and record["sent"].get("state") == "queued":
                record["sent"].update(state="failed", code="unpaired", reason="the bridge was removed", at=time.time())
                link.save_sent(queue, record)
    finally:
        queue_store.release_owner_lock(guard, remove=False)
    for entry in own_rooms:
        if not rooms.is_extra(entry):
            rooms.promote(queue, args.name, entry.get("id"))  # an extra bot there becomes the main one
        else:
            rooms.announce_bots(queue, entry.get("id"))  # the other machines forget it
    for file_name, data, room in kept:
        main = rooms.main_bridge(queue, room)
        if main is not None:
            link.spool_write(link.outbox(queue, main), file_name, data)
    print(f"Removed the {args.name} bridge. Messages already received stay; the bot itself is untouched in Telegram.")
    return 0


def assign(args: argparse.Namespace) -> int:
    """Give a topic of a forum room to a session here (section 15); the secretary runs this when told to."""
    from ..engine import bridge_sync, rooms
    from ..store import link
    from ..store import records as queue_store
    from .messages import _refused
    queue = _queue(args)
    room_text, _, topic_text = args.topic.rpartition(":")
    guard = link.lock(queue)
    try:
        if "@" in args.session:
            raise Refused("invalid_record", f"{args.session} is on another machine: ask that machine's secretary (@ its "
                                            "bot in the group, or reins send), and it runs reins bridge assign there")
        if link.load_session(queue, args.session) is None:
            raise Refused("unknown_name", f"no session is named {args.session} here; register it first")
        found = []
        for bridge in link.bridges(queue):
            if args.bridge not in (None, bridge["name"]):
                continue
            state = link.load_rooms(queue, str(bridge["name"]))
            for room in state["rooms"].values():
                if room.get("forum") and not rooms.is_extra(room) and (not room_text or str(room.get("id")) == room_text):
                    found.append((str(bridge["name"]), state, room["id"]))
        if len(found) != 1:
            raise Refused("unknown_name", "no forum group with that topic reaches this machine" if not found else
                                          "several forum groups reach this machine; give the topic as ROOM:TOPIC")
        name, state, room = found[0]
        topic = next((value["topic"] for value in state["topics"].values()
                      if value.get("room") == room and str(value.get("topic")) == topic_text), None)
        if topic is None:
            try:
                topic = int(topic_text)
            except ValueError:
                raise Refused("invalid_record", f"{args.topic} is not a topic id") from None
        key = rooms._key(room, topic)
        # A session has at most one topic: giving it this one takes away the one it had. A topic another machine
        # has is taken too: the note posted below is the latest one there, so every machine follows it (section 19).
        state["topics"] = {k: v for k, v in state["topics"].items() if v.get("session") != args.session or k == key}
        earlier = state["topics"].get(key, {})
        state["topics"][key] = {"room": room, "topic": topic, "session": args.session, "title": earlier.get("title"),
                                "announced": earlier.get("announced"), "at": time.time()}
        link.save_rooms(queue, name, state)
        link.spool_write(link.outbox(queue, name), f"k-topic-{time.time_ns()}.json",
                         json.dumps({"kind": "announce", "room": room, "topic": topic,
                                     "session": args.session}).encode("utf-8"))
    except Refused as error:
        return _refused(error)
    finally:
        queue_store.release_owner_lock(guard, remove=False)
    print(f"Topic {topic} of the {name} bridge's group now reaches {args.session}; a note says so in the topic.")
    return 0


def sync(args: argparse.Namespace) -> int:
    from ..engine import bridge_sync
    return bridge_sync.run(_queue(args), args.bridge)


def add_parsers(sub: argparse._SubParsersAction) -> None:
    bridge_parser = sub.add_parser("bridge", help="Reach a session from a chat app (Telegram), and let it write to you")
    actions = bridge_parser.add_subparsers(dest="bridge_action", required=True)
    tg = actions.add_parser("telegram", help="Connect a Telegram bot to one session; prints a pairing code")
    tg.add_argument("--token-file", required=True, help="File holding the bot token from BotFather")
    tg.add_argument("--to", required=True, help="The session its messages go to (a name from reins session list)")
    tg.add_argument("--name", default="telegram", help="The bridge's name, used in the address me@NAME (default: telegram)")
    tg.add_argument("--as", dest="recipient", default="me", help="Your name in that address (default: me)")
    tg.add_argument("--wake", choices=("resume", "never"),
                    help="resume (default): its messages start a closed session, as local messages do. never: they wait")
    tg.add_argument("--queue-dir", help="Wakeup queue directory")
    list_parser = actions.add_parser("list", help="Bridges, their bots, sessions and whether messages get through")
    list_parser.add_argument("--json", action="store_true", help="Print JSON")
    list_parser.add_argument("--queue-dir", help="Wakeup queue directory")
    assign_parser = actions.add_parser("assign", help="Give a topic of the group to a session here (the secretary's job)")
    assign_parser.add_argument("--topic", required=True, help="The topic id, or ROOM:TOPIC, as the note about it says")
    assign_parser.add_argument("session", help="The session that answers in that topic from now on")
    assign_parser.add_argument("--bridge", help="The bridge whose group it is, when there are several")
    assign_parser.add_argument("--queue-dir", help="Wakeup queue directory")
    remove_parser = actions.add_parser("remove", help="Remove a bridge")
    remove_parser.add_argument("name")
    remove_parser.add_argument("--queue-dir", help="Wakeup queue directory")
    sync_parser = sub.add_parser("_bridge-sync", help=argparse.SUPPRESS)
    sync_parser.add_argument("--bridge", required=True, help=argparse.SUPPRESS)
    sync_parser.add_argument("--queue-dir", help=argparse.SUPPRESS)


def dispatch(args: argparse.Namespace) -> int:
    if args.mode == "_bridge-sync":
        return sync(args)
    from .messages import _writes_state
    command = {"telegram": _writes_state(telegram), "list": list_bridges, "remove": _writes_state(remove),
               "assign": _writes_state(assign)}[args.bridge_action]
    return command(args)
