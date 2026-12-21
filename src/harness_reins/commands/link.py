"""reins link connect, list and remove: pair this machine with another one so their sessions can talk.

Also the two hidden commands the pairing runs on its own: ``_link-box``, which an
SSH connection runs on the machine that hosts the mailbox, and ``_link-sync``,
which the daemon keeps running for each paired machine.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ..core import linkwire
from ..core.messages import Refused
from ..store import layout

# The parser is built on every reins call; the engine is imported only when a link command runs.

TRANSPORT = {"ssh": "SSH", "dir": "shared directory"}


def _queue(args: argparse.Namespace) -> Path:
    return layout.queue_dir(args).expanduser().absolute()


def _daemon_note(queue: Path) -> None:
    from ..tower.main import read_daemon_runtime
    runtime = read_daemon_runtime()
    if runtime is None or runtime.get("queue_dir") != str(queue.resolve()):
        print("Note: no Reins daemon is running for this queue, and it is what carries messages. Start it with: "
              "reins setup --enable --now", file=sys.stderr)


def connect(args: argparse.Namespace) -> int:
    from ..engine import mailbox, peering
    from ..store import link
    from ..store import records as queue_store
    from .messages import _refused
    queue = _queue(args)
    queue_store.ensure_daemon_dirs(queue)
    try:
        if getattr(args, "via_group", None):
            from ..engine import group_pairing
            if args.host or args.code or args.standing or args.on_start:
                raise Refused("invalid_record", "--via-group takes --ssh DEST or --dir DIR [--via HOST], nothing else")
            print(group_pairing.ask(queue, linkwire.validate_alias(args.via_group), ssh=args.ssh,
                                    directory=args.dir, via=args.via))
            return 0
        if getattr(args, "ssh", None):
            raise Refused("invalid_record", "--ssh goes with --via-group: how the other machine reaches this one")
        if args.dir and args.host:
            raise Refused("invalid_record", "give either an SSH host or --dir, not both")
        if args.via and not args.dir:
            raise Refused("invalid_record", "--via HOST goes with --dir PATH: the shared directory as HOST sees it")
        if args.via and (args.standing or args.on_start):
            raise Refused("invalid_record", "--via works for a pairing code, not with --standing or --on-start")
        wake = args.wake or "resume"  # as on one machine: a closed session is started when its harness allows it
        if (args.standing or args.on_start) and not args.dir:
            raise Refused("invalid_record", "--standing and --on-start go with --dir PATH, the shared directory")
        if args.rule and not args.on_start:
            raise Refused("invalid_record", "--as names the machines started from an image; it goes with --on-start")
        if args.standing:
            if args.code or args.on_start or args.name:
                raise Refused("invalid_record", "--standing makes this the main machine; it takes only --dir and --wake")
            from ..engine import joining
            code = joining.stand(queue, args.dir, wake=wake)
            print("This machine is now the main one for that directory. In the container you make the image from, run "
                  "(with the path the directory has there):")
            print(f"  reins link connect --dir {args.dir} --code {code} --on-start --as 'NAME-{{n}}'")
            print("Every machine started from that image pairs with this one by itself. The code holds the key of "
                  "those pairings: keep the image private, or leave --code out and give the code at start as "
                  f"{joining.CODE_ENV}. Run --standing again for a new code; `reins link remove --standing` ends it.")
        elif args.on_start:
            from ..engine import joining
            unpaired = joining.prepare(queue, args.dir, args.code, rule=args.rule, name=args.name, wake=wake)
            if unpaired:
                print(f"Unpaired {', '.join(unpaired)}: a template keeps no pairings, so no copy inherits them.")
            print("This machine is now a template: it does not join itself. Commit it as an image. A copy started "
                  f"under another host name joins through {args.dir} and is named "
                  f"{args.rule or 'by ' + joining.NAME_ENV + ' or ' + linkwire.DEFAULT_RULE} on the main machine.")
            if not args.code:
                print(f"Give each copy the join code when it starts: -e {joining.CODE_ENV}=reins-join:...")
            print(f"Where the shared directory has another path on a machine, set {joining.DIR_ENV} there.")
            _daemon_note(queue)
            return 0
        elif args.dir and args.code:
            peer = peering.join_dir(queue, args.dir, args.code, alias=args.name, wake=wake, via=args.via)
            through = f"{args.dir} on {args.via}" if args.via else args.dir
            print(f"Paired with {peer['alias']} through {through}. Send to its sessions as NAME@{peer['alias']}.")
        elif args.dir:
            peer, code = peering.invite_dir(queue, args.dir, alias=args.name, wake=wake, via=args.via)
            if args.via:
                print(f"Offered the pairing in {args.dir} on {args.via}; this machine reads and writes it over SSH.")
            print("On the other machine, run (with its own path to the same shared directory):")
            print(f"  reins link connect --dir {args.dir} --code {code}")
            print("This pairing code holds the pair's key: pass it on by hand, and only once. The pairing finishes "
                  "by itself when the other machine accepts; `reins link list` shows it.")
        elif args.host:
            known = link.load_peer(queue, args.host) if _is_alias(args.host) else None
            if known is not None and not args.name:
                if args.wake is None:
                    print(f"{args.host} is already paired. To let its messages start a closed session here, or stop "
                          f"them: reins link connect {args.host} --wake resume|never. To pair again: "
                          f"reins link remove {args.host}, then connect.")
                    return 0
                # A setting of this side only: the pairing itself stays as it is.
                guard = link.lock(queue)
                try:
                    link.save_peer(queue, dict(known, wake=args.wake))
                finally:
                    queue_store.release_owner_lock(guard, remove=False)
                print(f"Messages from {args.host} may "
                      f"{'now start a closed session headless' if args.wake == 'resume' else 'no longer start a closed session'}.")
                return 0
            peer = peering.connect_ssh(queue, args.host, alias=args.name, wake=wake)
            print(f"Paired with {peer['alias']} over SSH; this machine carries messages both ways. "
                  f"Send to its sessions as NAME@{peer['alias']}.")
        else:
            raise Refused("invalid_record", "connect to what? Give an SSH host (reins link connect HOST) or a shared "
                                            "directory (reins link connect --dir PATH)")
    except Refused as error:
        return _refused(error)
    except mailbox.MailboxError as error:
        print(f"reins: could not reach the other machine: {error}", file=sys.stderr)
        print("Check that `ssh HOST` works without a password prompt and that Reins is installed there "
              "(`reins setup` puts it at ~/.reins/bin/reins).", file=sys.stderr)
        return 2
    if wake == "never":
        print("Messages from it never start a closed session here; they wait until the session opens.")
    _daemon_note(queue)
    return 0


def _dir_where(peer: dict) -> str:
    if not peer.get("path"):
        return ""
    return f"{peer['path']} (on {peer['via']}, over SSH)" if peer.get("via") else str(peer["path"])


def _is_alias(text: str) -> bool:
    try:
        linkwire.validate_alias(text)
        return True
    except Refused:
        return False


def _met(queue: Path) -> list:
    """(bridge, machine) for every distinct node met in an active room of a paired bridge."""
    from ..engine import rooms
    seen: set[str] = set()
    found = []
    for bridge_name, _, machine in rooms.room_machines(queue):
        node = str(machine["node"])
        if node not in seen:
            seen.add(node)
            found.append((bridge_name, machine))
    return found


def _channel(queue: Path, alias: str, peer: dict) -> str:
    """Which way a message to ``alias`` goes now: the direct link, or the group while that is down."""
    import time
    from ..engine import messages
    if peer.get("state") != "active":
        return ""
    if not messages._link_down(queue, alias, time.time()):
        return "direct link"
    route = messages._room_route(queue, alias, str(peer.get("node")))
    return (f"the group of the {route['bridge']} bridge (the direct link has failed for over a minute)" if route
            else "waiting: the direct link is down and no group reaches it")


def list_peers(args: argparse.Namespace) -> int:
    from ..engine import link_sync
    from ..store import link
    queue = _queue(args)
    standing, joins = link.load_standing(queue), link.load_join(queue)
    joining = link.load_join_status(queue) if joins is not None else None
    if joining and joining.get("state") == "joined":  # what the main machine calls this one arrives later
        joined = link.load_peer(queue, str(joining.get("alias"))) if joining.get("alias") else None
        joining = dict(joining, known_as=(joined or {}).get("known_as"))
    rows = []
    for peer in link.peers(queue):
        alias = str(peer["alias"])
        status = link.load_status(queue, alias)
        rows.append({
            "alias": alias, "node": peer.get("node"), "state": peer.get("state"),
            "transport": peer.get("transport"), "role": peer.get("role"),
            "where": peer.get("host") or _dir_where(peer) or "connects to this machine",
            "wake": peer.get("wake"), "protocol": peer.get("protocol"), "paired_at": peer.get("paired_at"),
            "running": link_sync.running(queue, alias),
            "waiting_to_send": len(link.spool_files(link.outbox(queue, alias))),
            "names": [f"{item['name']}@{alias}" for item in link.load_names(queue, alias)],
            "problem": link_sync.problem(queue, alias),
            "last_ok": max((str(value) for key, value in status.items() if key.endswith("_ok_at")), default=None),
            "joined_with_code": bool(peer.get("join")), "known_as": peer.get("known_as"),
            "channel": _channel(queue, alias, peer),
        })
    paired_nodes = {row.get("node") for row in rows if row.get("node")}
    pending_aliases = {row.get("alias") for row in rows if not row.get("node")}
    met = _met(queue)
    name_counts: dict[object, set[object]] = {}
    for _, machine in met:
        if machine.get("name") and machine.get("node"):
            name_counts.setdefault(machine["name"], set()).add(machine["node"])
    groups = []
    for bridge_name, machine in met:
        node = machine.get("node")
        name = machine.get("name")
        if node in paired_nodes or (node is None and name in pending_aliases):
            continue
        duplicate = len(name_counts.get(name, set())) > 1
        address = node if duplicate and isinstance(node, str) else name
        groups.append({"alias": address, "machine": name, "node": node, "duplicate_name": duplicate,
                       "state": "group", "bot": machine.get("bot"), "bridge": bridge_name, "channel": "group"})
    if args.json:
        print(json.dumps(rows + groups, ensure_ascii=False, indent=2))
        return 0
    for row in groups:
        dup = (f" (machine {row['machine']}, duplicate name; address as NAME@{row['alias']}"
               + (f" or NAME@{str(row['bot']).lower()}" if row.get("bot") else "") + ")"
               if row["duplicate_name"] else "")
        print(f"{row['alias']:<18} group    no direct link{dup}; messages go through the group of the {row['bridge']} "
              f"bridge (@{row['bot']}). To pair directly: reins link connect --via-group {row['alias']} ...")
    if groups and not rows:
        return 0
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    if standing:
        members = sum(1 for row in rows if row["joined_with_code"])
        print(f"Join code open for {standing.get('dir')}: {members} machine(s) joined with it "
              "(reins link remove --standing ends it)")
    if joining is not None:
        print(f"Joining: {_joining_text(joining)}")
    if not rows and (standing or joins):
        return 0
    if not rows:
        print("No paired machines. Pair one with: reins link connect HOST  (or --dir PATH for a shared directory)")
        return 0
    for row in rows:
        how = TRANSPORT.get(str(row["transport"]), row["transport"])
        if row["role"] == "carrier":
            how += ", this machine carries"
        elif row["role"] == "host":
            how += ", it carries"
        if row["joined_with_code"]:
            how += ", joined with the join code"
        print(f"{row['alias']:<16} {row['state']:<8} {how}  {row['where']}")
        if row["channel"]:
            print(f"    now: {row['channel']}")
        if row["known_as"]:
            print(f"    it calls this machine {row['known_as']}")
        if row["state"] == "pending":
            print("    waiting for the other machine to accept the pairing code")
            continue
        print(f"    carrier {'running' if row['running'] else 'not running'}; last contact {row['last_ok'] or 'never'}; "
              f"{row['waiting_to_send']} file(s) waiting to go; closed sessions "
              f"{'may be' if row['wake'] == 'resume' else 'are not'} started by its messages")
        if row["names"]:
            print(f"    sessions: {', '.join(row['names'])}")
        if row["problem"]:
            print(f"    NOT GETTING THROUGH: {row['problem']}")
    return 0


def _joining_text(status: dict) -> str:
    state = status.get("state")
    if state == "template":
        return ("this machine is a template and does not join; a copy started under another host name does "
                "(do not give a copy the template's --hostname)")
    if state == "joined":
        known = f"; the main machine calls this one {status['known_as']}" if status.get("known_as") else \
            "; waiting for the main machine to confirm (is its daemon running?)"
        return f"joined, the main machine is {status.get('alias')} here{known}"
    return f"NOT JOINED: {status.get('error') or 'not tried yet; the daemon tries on its next round'}"


def remove(args: argparse.Namespace) -> int:
    from ..engine import peering
    from .messages import _refused
    if args.standing:
        from ..engine import joining
        if args.alias:
            print("reins: give either a machine or --standing", file=sys.stderr)
            return 2
        directory = joining.stop(_queue(args))
        print(f"The join code for {directory} no longer works; machines that joined with it stay paired."
              if directory else "There is no join code open on this machine.")
        return 0
    if not args.alias:
        print("reins: which machine? Give its name from reins link list", file=sys.stderr)
        return 2
    try:
        result = peering.remove(_queue(args), args.alias)
    except Refused as error:
        return _refused(error)
    told = {True: "it was told", False: "it could not be told now and will stop hearing from this one",
            "next": "it finds out the next time it connects"}[result["told"]]
    print(f"Unpaired {args.alias}; {told}. Messages already received stay.")
    return 0


def box(args: argparse.Namespace) -> int:
    """Hidden ``reins _link-box``: what an SSH connection runs here. JSON in on stdin, JSON out on stdout."""
    from ..engine import mailbox, peering
    from ..store import link
    from ..store import records as queue_store
    queue = _queue(args)
    try:
        request = json.loads(sys.stdin.buffer.read(64 * 1024 * 1024).decode("utf-8"))
    except (UnicodeError, ValueError):
        print(json.dumps({"error": "the request is not JSON"}))
        return 0
    if args.dir:
        if args.pair or args.hello:  # a key restricted to one SSH mailbox stays restricted to it
            answer: object = {"error": "this key may only use its own mailbox", "code": "permission_denied"}
        else:
            answer = mailbox.serve_dir(args.dir, request, create=args.create)
    elif args.hello:
        if args.pair:
            answer = {"error": "this key may only use its mailbox, not pair again", "code": "permission_denied"}
        else:
            queue_store.ensure_daemon_dirs(queue)
            answer = peering.serve_hello(queue, request)
    else:
        pair = request.get("pair") if isinstance(request, dict) else None
        root = link.mailbox_root(queue, str(pair)) if linkwire.is_pair_id(pair) else None
        paired = root is not None and any(peer.get("pair") == pair and peer.get("role") == "host"
                                          for peer in link.peers(queue))
        if args.pair and pair != args.pair:
            answer = {"error": "this key may only use its own mailbox", "code": "permission_denied"}
        elif paired:
            answer = mailbox.serve(root, request)
        else:  # the carrier drops its side of the pairing when it hears this
            answer = {"error": "no such pairing on this machine; pair again with reins link connect",
                      "code": "unknown_peer"}
    sys.stdout.write(json.dumps(answer))
    sys.stdout.flush()
    return 0


def sync(args: argparse.Namespace) -> int:
    """Hidden ``reins _link-sync --peer ALIAS``, started by the daemon."""
    from ..engine import link_sync
    return link_sync.run(_queue(args), args.peer)


def add_parsers(sub: argparse._SubParsersAction) -> None:
    link_parser = sub.add_parser("link", help="Pair this machine with another so their sessions can message each other")
    actions = link_parser.add_subparsers(dest="link_action", required=True)
    connect_parser = actions.add_parser(
        "connect", help="Pair over SSH (reins link connect HOST) or a shared directory (--dir PATH)")
    connect_parser.add_argument("host", nargs="?", help="An SSH destination this machine can reach, as for `ssh`")
    connect_parser.add_argument("--dir", help="A directory both machines see; the first machine gets a pairing code")
    connect_parser.add_argument("--code", help="With --dir: the code the other machine printed")
    connect_parser.add_argument("--via", metavar="HOST",
                                help="With --dir: the shared directory is on SSH host HOST, not on this machine. "
                                     "This machine reads and writes it over SSH; HOST only stores the files, "
                                     "knows no key, and needs a Reins that has --via too")
    connect_parser.add_argument("--name", help="What to call the other machine here (default: its host name)")
    connect_parser.add_argument("--wake", choices=linkwire.WAKE_MODES,
                                help="resume (default): its messages start a closed session as messages on this "
                                     "machine do, which costs model usage. never: they wait until the session opens. "
                                     "With the name of a machine already paired, only changes this")
    connect_parser.add_argument("--standing", action="store_true",
                                help="With --dir: hand out a join code that every machine started from one image "
                                     "can pair with (docs/design/link-join.md)")
    connect_parser.add_argument("--on-start", action="store_true",
                                help="With --dir and a join code: make this machine a template for an image; each "
                                     "copy joins by itself when it starts")
    connect_parser.add_argument("--as", dest="rule", metavar="RULE",
                                help="With --on-start: how the main machine names each copy, e.g. 'gpu-{n}' "
                                     "({n}: the next free number, {host}: its host name; default node-{n})")
    connect_parser.add_argument("--via-group", metavar="MACHINE",
                                help="Ask in the Telegram group where this machine met MACHINE's bot; once you "
                                     "answer the question there with 同意, the two exchange what the pairing needs "
                                     "(with --ssh or --dir) and pair by themselves")
    connect_parser.add_argument("--ssh", metavar="DEST",
                                help="With --via-group: the SSH destination MACHINE reaches this machine at")
    connect_parser.add_argument("--queue-dir", help="Wakeup queue directory")
    list_parser = actions.add_parser("list", help="Paired machines, their sessions and whether messages get through")
    list_parser.add_argument("--json", action="store_true", help="Print JSON")
    list_parser.add_argument("--queue-dir", help="Wakeup queue directory")
    remove_parser = actions.add_parser("remove", help="Unpair a machine")
    remove_parser.add_argument("alias", nargs="?", help="Its name in reins link list")
    remove_parser.add_argument("--standing", action="store_true", help="End this machine's join code instead")
    remove_parser.add_argument("--queue-dir", help="Wakeup queue directory")
    box_parser = sub.add_parser("_link-box", help=argparse.SUPPRESS)
    box_parser.add_argument("--hello", action="store_true", help=argparse.SUPPRESS)
    box_parser.add_argument("--pair", help=argparse.SUPPRESS)
    box_parser.add_argument("--dir", help=argparse.SUPPRESS)
    box_parser.add_argument("--create", action="store_true", help=argparse.SUPPRESS)
    box_parser.add_argument("--queue-dir", help=argparse.SUPPRESS)
    sync_parser = sub.add_parser("_link-sync", help=argparse.SUPPRESS)
    sync_parser.add_argument("--peer", required=True, help=argparse.SUPPRESS)
    sync_parser.add_argument("--queue-dir", help=argparse.SUPPRESS)


def dispatch(args: argparse.Namespace) -> int:
    if args.mode == "_link-box":
        return box(args)
    if args.mode == "_link-sync":
        return sync(args)
    from .messages import _writes_state
    command = {"connect": _writes_state(connect), "list": list_peers, "remove": _writes_state(remove)}[args.link_action]
    return command(args)
