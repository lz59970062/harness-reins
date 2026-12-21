"""``reins group``: the group's resources and greetings (docs/design/bridges.md, sections 18 and 20)."""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Optional

from ..core import linkwire
from ..core.messages import Refused
from ..store import layout


def _queue(args: argparse.Namespace) -> Path:
    return layout.queue_dir(args).expanduser().absolute()


def _rooms(queue: Path, bridge_name: Optional[str]) -> list[tuple[str, dict]]:
    """(bridge, room) for every group a bridge here accepted, forum rooms with admin rights first."""
    from ..store import link
    found = []
    for bridge in link.bridges(queue):
        if bridge_name not in (None, bridge["name"]):
            continue
        for room in link.load_rooms(queue, str(bridge["name"]))["rooms"].values():
            if not room.get("extra_of"):  # an extra bot's room is its main bridge's (section 23)
                found.append((str(bridge["name"]), room))
    found.sort(key=lambda item: (not (item[1].get("forum") and item[1].get("admin")), float(item[1].get("since") or 0)))
    return found


def _room(queue: Path, args: argparse.Namespace) -> tuple[str, dict]:
    found = _rooms(queue, getattr(args, "bridge", None))
    if getattr(args, "room", None) is not None:
        found = [item for item in found if str(item[1].get("id")) == str(args.room)]
    if not found:
        raise Refused("unknown_peer", "no group reaches this machine yet: add its bot to one yourself")
    return found[0]


def resources_list(args: argparse.Namespace) -> int:
    from ..engine import resources
    queue = _queue(args)
    rows = []
    for bridge_name, room in _rooms(queue, args.bridge):
        for name, versions in sorted(resources.index(queue, room["id"]).items()):
            effective = resources.current(queue, room["id"], name)
            pending = [item for item in versions if not item.get("approved")
                       and int(item["version"]) > int((effective or {}).get("version") or 0)]
            rows.append({"group": room.get("title") or room.get("id"), "room": room["id"], "bridge": bridge_name,
                         "name": name, "version": (effective or {}).get("version"), "by": (effective or {}).get("by"),
                         "path": str(resources.path_of(queue, room["id"], effective)) if effective else None,
                         "awaiting_approval": [item["version"] for item in pending]})
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    if not rows:
        print("No group resources yet. The person uploads a text file with the caption `#群资源 NAME` in the group, "
              "or a session runs: reins group put NAME --file FILE")
        return 0
    for row in rows:
        version = f"version {row['version']} by {row['by']}" if row["version"] else "no approved version"
        print(f"{row['name']:<24} {version}  ({row['group']})")
        if row["path"]:
            print(f"    {row['path']}")
        if row["awaiting_approval"]:
            print(f"    awaiting the person's 同意: version(s) {', '.join(map(str, row['awaiting_approval']))}")
    return 0


def show(args: argparse.Namespace) -> int:
    from ..engine import resources
    queue = _queue(args)
    try:
        _, room = _room(queue, args)
        if args.version is not None:
            entry = next((item for item in resources.index(queue, room["id"]).get(args.name) or []
                          if int(item["version"]) == args.version), None)
        else:
            entry = resources.current(queue, room["id"], args.name)
        if entry is None:
            raise Refused("unknown_name", f"no group resource {args.name}" + (f" version {args.version}"
                                                                             if args.version is not None else ""))
    except Refused as error:
        from .messages import _refused
        return _refused(error)
    path = resources.path_of(queue, room["id"], entry)
    if args.path:
        print(path)
        return 0
    sys.stdout.write(path.read_text(encoding="utf-8"))
    return 0


def put(args: argparse.Namespace) -> int:
    from ..engine import messages, resources
    from ..store import link
    from .messages import _refused
    queue = _queue(args)
    try:
        if (args.file is None) == (args.message is None):
            raise Refused("invalid_record", "give the content as --file FILE or -m TEXT, one of them")
        bridge_name, room = _room(queue, args)
        current = messages.current_session(args)
        sender = messages.name_of(queue, *current) if current else None
        name = args.name
        if name == resources.MEMORY:
            binding = next((value for value in link.load_rooms(queue, bridge_name)["topics"].values()
                            if value.get("room") == room["id"] and value.get("session") == sender and sender), None)
            if binding is None:
                raise Refused("unknown_name", "this session has no topic in that group, so it has no topic memory; "
                                              "name the resource instead")
            name = resources.memory_name(binding["topic"])
        if not resources.valid_name(name):
            raise Refused("invalid_record", f"{name!r} is not a resource name: letters, digits, Chinese, - _ . "
                                            "up to 64 characters")
        if args.file is not None:
            source = Path(args.file).expanduser()
            data = source.read_bytes()
        else:
            data = args.message.encode("utf-8")
        if len(data) > resources.SIZE_LIMIT:
            raise Refused("invalid_record", "a group resource holds at most 1 MB of text")
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            raise Refused("invalid_record", "a group resource is UTF-8 text") from None
        with tempfile.TemporaryDirectory() as scratch:
            staged = Path(scratch) / "resource.md"
            staged.write_bytes(data)
            resources.queue_post(queue, bridge_name, room["id"], name, staged,
                                 by=f"{sender or 'shell'}@{link.node_name(queue)}")
    except (Refused, OSError) as error:
        if isinstance(error, OSError):
            error = Refused("invalid_record", str(error))
        return _refused(error)
    waits = " It takes effect once the person says 同意 in the group's 群资源 topic." if name == resources.RULES else ""
    print(f"Posting the group resource {name} in {room.get('title') or room['id']}; every machine there keeps a "
          f"copy.{waits}")
    return 0


def sync(args: argparse.Namespace) -> int:
    """Greet every bot in each group again: after a machine was off for over a day, or a greeting went missing."""
    from ..engine import chat, rooms
    from ..store import link
    queue = _queue(args)
    count = 0
    for bridge_name, room in _rooms(queue, args.bridge):
        own = link.node_name(queue)
        text = rooms.hello(queue, None, room["id"], f"{chat.BROADCAST}hello from {own}", room)
        link.spool_write(link.outbox(queue, bridge_name), f"k-hello-{time.time_ns()}.json",
                         json.dumps({"kind": "notice", "room": room["id"], "text": text}).encode("utf-8"))
        # Bots that cannot read unaddressed bot messages miss the line above: greet each admin bot by name too.
        link.spool_write(link.outbox(queue, bridge_name), f"k-hello-{time.time_ns()}-each.json",
                         json.dumps({"kind": "discover", "room": room["id"]}).encode("utf-8"))
        count += 1
    print(f"Greeting {count} group(s); each machine there answers, and the one that answers General sends again "
          "any resources this machine lacks." if count else "No group reaches this machine yet.")
    return 0


def add_parsers(sub: argparse._SubParsersAction) -> None:
    group_parser = sub.add_parser("group", help="The Telegram group's shared resources (rules, topic memories, files)")
    actions = group_parser.add_subparsers(dest="group_action", required=True)
    listing = actions.add_parser("resources", help="List the group's resources and where this machine keeps them")
    listing.add_argument("--json", action="store_true", help="Print JSON")
    showing = actions.add_parser("show", help="Print a resource (the approved version of the rules)")
    showing.add_argument("name", help="rules, topic-<id>, or another resource's name")
    showing.add_argument("--version", type=int, help="A version number from reins group resources")
    showing.add_argument("--path", action="store_true", help="Print the local file's path instead")
    putting = actions.add_parser("put", help="Post a new version of a resource in the group")
    putting.add_argument("name", help="rules, memory (this session's topic), or any name")
    putting.add_argument("--file", help="A UTF-8 text file, at most 1 MB")
    putting.add_argument("-m", "--message", help="The text itself")
    syncing = actions.add_parser("sync", help="Greet the group's bots again and fetch missing resources")
    for parser in (listing, showing, putting, syncing):
        parser.add_argument("--bridge", help="The bridge whose group it is, when there are several")
        parser.add_argument("--queue-dir", help="Wakeup queue directory")
    for parser in (showing, putting):
        parser.add_argument("--room", help="The group's id, when a bridge is in several")
    for parser in (putting,):
        parser.add_argument("--agent", help=argparse.SUPPRESS)
        parser.add_argument("--session", help=argparse.SUPPRESS)


def dispatch(args: argparse.Namespace) -> int:
    from .messages import _writes_state
    return {"resources": resources_list, "show": show, "put": _writes_state(put),
            "sync": _writes_state(sync)}[args.group_action](args)
