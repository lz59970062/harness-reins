"""A direct pairing agreed in a group: asked there, approved by the person, then set up
(docs/design/bridges.md, section 21).

1. ``reins link connect --via-group MACHINE --ssh DEST`` (or ``--dir DIR [--via HOST]``): this machine's bot asks
   in the group. The question carries neither the address nor any key.
2. The person answers that question with "同意". Only the person counts; the ask is void after ten minutes.
3. Then, and only then, the two exchange what the pairing needs. SSH: the asking machine sends its SSH address,
   the other runs ``reins link connect`` to it. Shared directory: each sends a Diffie-Hellman public number, both
   work out the same key, the asking machine offers the pairing in the directory and the other joins it. The key
   itself never appears in the group.
4. The result is said in the group.

Runs inside ``_bridge-sync`` (``answer``, ``control``) and the CLI (``ask``).
"""
from __future__ import annotations

import hashlib
import json
import secrets
import time
from pathlib import Path
from typing import Mapping, Optional

from ..core import linkwire
from ..core.messages import Refused
from ..store import link
from ..store import records as queue_store

TAG = "reins-pair "
ASK_SECONDS = 600
# RFC 3526, group 14: the 2048-bit MODP prime, generator 2.
PRIME = int(
    "FFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD129024E088A67CC74020BBEA63B139B22514A08798E3404DD"
    "EF9519B3CD3A431B302B0A6DF25F14374FE1356D6D51C245E485B576625E7EC6F44C42E9A637ED6B0BFF5CB6F406B7ED"
    "EE386BFB5A899FA5AE9F24117C4B1FE649286651ECE45B3DC2007CB8A163BF0598DA48361C55D39A69163FA8FD24CF5F"
    "83655D23DCA3AD961C62F356208552BB9ED529077096966D670C354E4ABC9804F1746C08CA18217C32905E462E36CE3B"
    "E39E772C180E86039B2783A2EC07A28FB5C55DF06F4C52C9DE2BCBF6955817183995497CEA956AE515D2261898FA0510"
    "15728E5A8AACAA68FFFFFFFFFFFFFFFF", 16)
GENERATOR = 2


def _parse(text: str) -> Optional[dict[str, object]]:
    _, sep, tail = text.rpartition("\n" + TAG)
    if not sep or "\n" in tail:
        return None
    try:
        body = json.loads(tail)
    except ValueError:
        return None
    if not isinstance(body, dict) or not isinstance(body.get("id"), str) or not isinstance(body.get("step"), str):
        return None
    return body


def _line(body: Mapping[str, object]) -> str:
    return TAG + json.dumps(body, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _public(secret: int) -> str:
    return format(pow(GENERATOR, secret, PRIME), "x")


def _key(secret: int, theirs: str, ask: str) -> str:
    """The pairing key both machines work out from their own secret and the other's public number."""
    number = int(theirs, 16)
    if not 1 < number < PRIME - 1:
        raise ValueError("an unusable Diffie-Hellman number")
    shared = pow(number, secret, PRIME)
    return hashlib.sha256(f"{ask}:{shared:x}".encode("ascii")).hexdigest()


def _save(queue: Path, bridge_name: str, ask_id: str, change) -> dict[str, object]:
    from . import rooms
    result: dict[str, object] = {}
    def apply(state: dict) -> None:
        now = time.time()
        state["asks"] = {key: value for key, value in state["asks"].items()
                         if now - float(value.get("at") or 0) < ASK_SECONDS * 3}
        entry = state["asks"].get(ask_id)
        if entry is not None:
            change(entry)
            result.update(entry)
    rooms._update(queue, bridge_name, apply)
    return result


def _say(queue: Path, bridge_name: str, bot, room: object, text: str, reply_to: object = None) -> None:
    from . import rooms
    rooms.post(queue, bridge_name, bot, room, text, reply_to)


# The asking side (CLI) ------------------------------------------------------------------------------------------

def ask(queue: Path, machine_name: str, *, ssh: Optional[str], directory: Optional[str],
        via: Optional[str]) -> str:
    """Queue the question in a group where this machine met ``machine_name``'s bot; what to tell the user."""
    from . import rooms, telegram
    if bool(ssh) == bool(directory):
        raise Refused("invalid_record", "with --via-group give --ssh DEST (how the other machine reaches this one) "
                                        "or --dir DIR (a directory both see), one of them")
    if link.load_peer(queue, machine_name) is not None or (
            linkwire.is_node_id(machine_name) and link.peer_by_node(queue, machine_name) is not None):
        raise Refused("already_paired", f"{machine_name} is already paired here; nothing was asked")
    route = rooms.resolve_machine(queue, machine_name)
    if route is not None:
        name = str(route["bridge"])
        bot_id = str(route["bot_id"])
        raw_name = str(route.get("name") or machine_name)
        node = str(route["node"])
        duplicate = len(rooms.name_nodes(queue, raw_name)) > 1
        peer_name = node if duplicate and linkwire.is_node_id(node) else raw_name
        label = f"{raw_name} ({node})" if duplicate else raw_name
        ask_id = f"a-{secrets.token_hex(6)}"
        mode = "ssh" if ssh else "dir"
        own = link.node_name(queue)
        entry = {"role": "asker", "mode": mode, "ssh": ssh, "dir": directory, "via": via, "peer": bot_id,
                 "peer_bot": route.get("bot"), "peer_name": peer_name, "room": route["room"], "at": time.time()}
        rooms._update(queue, name, lambda value: value["asks"].update({ask_id: entry}))
        how = "over SSH" if ssh else "through a shared directory"
        text = (f"{telegram.ADDRESS}{route.get('bot')}\n{own} asks to pair directly with {label} ({how}). "
                "Reply to this message with 同意 (or approve) to let the two machines exchange the address and key; "
                f"nothing is exchanged before that. The question expires in {ASK_SECONDS // 60} minutes.\n"
                + _line({"step": "ask", "id": ask_id, "mode": mode, "name": own}))
        link.spool_write(link.outbox(queue, name), f"k-pair-{time.time_ns()}.json",
                         json.dumps({"kind": "notice", "room": route["room"], "text": text,
                                     "ask": ask_id}, ensure_ascii=False).encode("utf-8"))
        return (f"Asked in the group of the {name} bridge. Say 同意 in the group's General (or reply it to the question) within "
                f"{ASK_SECONDS // 60} minutes; the two machines then pair by themselves and say how it went.")
    raise Refused("unknown_peer", f"no group here has met a machine called {machine_name}: add both machines' bots "
                                  "to one group first (reins bridge list shows whom each met)")


def asked(queue: Path, bridge_name: str, ask_id: str, message_id: object) -> None:
    """The question went out as ``message_id``: the person's answer to it is what counts."""
    _save(queue, bridge_name, ask_id, lambda entry: entry.update(message=message_id))


# In _bridge-sync ------------------------------------------------------------------------------------------------

def control(queue: Path, bridge_name: str, bot, me: str, bridge: Mapping[str, object], machine: Mapping[str, object],
            item: Mapping[str, object]) -> bool:
    """A pairing step from a machine met in the room, addressed to this bot. Whether ``item`` was one."""
    from . import rooms
    body = _parse(str(item.get("text") or ""))
    if body is None:
        return False
    sender, room, ask_id, step = str(item.get("sender")), item["room"], str(body["id"]), body["step"]
    if step == "ask":
        raw_name = machine.get("name")
        peer_node = str(machine.get("node") or "")
        duplicate = isinstance(raw_name, str) and len(rooms.name_nodes(queue, raw_name)) > 1
        peer_name = peer_node if duplicate and linkwire.is_node_id(peer_node) else raw_name
        entry = {"role": "answerer", "mode": body.get("mode"), "peer": sender, "peer_bot": machine.get("bot"),
                 "peer_name": peer_name, "room": room, "message": item.get("message_id"), "at": time.time()}
        rooms._update(queue, bridge_name, lambda value: value["asks"].setdefault(ask_id, entry))
        return True
    entry = link.load_rooms(queue, bridge_name)["asks"].get(ask_id)
    if entry is None or entry.get("peer") != sender or not entry.get("approved") or entry.get("done"):
        return True  # not asked here, from another bot, not approved (yet) or over: nothing is done
    try:
        if step == "address" and entry["role"] == "answerer" and entry.get("mode") == "ssh":
            _connect_ssh(queue, bridge_name, bot, entry, ask_id, str(body.get("ssh") or ""))
        elif step == "dh":
            _save(queue, bridge_name, ask_id, lambda value: value.update(theirs=str(body.get("dh") or ""),
                                                                         dir=body.get("dir") or value.get("dir"),
                                                                         via=body.get("via") or value.get("via")))
            _dir_step(queue, bridge_name, bot, ask_id)
        elif step == "offer" and entry["role"] == "answerer":
            _join(queue, bridge_name, bot, ask_id, str(body.get("pair") or ""))
    except (Refused, OSError, ValueError, KeyError) as exc:
        _failed(queue, bridge_name, bot, ask_id, str(exc))
    return True


def answer(queue: Path, bridge_name: str, bot, me: str, bridge: Mapping[str, object], item: Mapping[str, object]) -> bool:
    """The person answering a pairing question: approval starts the exchange. Whether ``item`` was one."""
    from . import resources
    reply_to = item.get("reply_to")
    state = link.load_rooms(queue, bridge_name)
    found = next(((key, entry) for key, entry in state["asks"].items()
                  if reply_to is not None and entry.get("message") == reply_to and entry.get("room") == item["room"]),
                 None)
    if found is None and item.get("topic") is None and str(item.get("text") or "").strip().lower() in resources.APPROVALS:
        # A plain yes in General answers the one question waiting there; with several, a reply must say which.
        open_asks = [(key, entry) for key, entry in state["asks"].items() if entry.get("room") == item["room"]
                     and not entry.get("approved") and not entry.get("done")
                     and time.time() - float(entry.get("at") or 0) <= ASK_SECONDS]
        found = open_asks[0] if len(open_asks) == 1 else None
    if found is None:
        return False
    ask_id, entry = found
    if str(item.get("text") or "").strip().lower() not in resources.APPROVALS:
        return True  # an answer to the question that is not a yes: nothing happens
    if time.time() - float(entry.get("at") or 0) > ASK_SECONDS or entry.get("approved"):
        return True
    entry = _save(queue, bridge_name, ask_id, lambda value: value.update(approved=True))
    address = f"/m@{entry.get('peer_bot')}"
    try:
        if entry["role"] == "asker" and entry.get("mode") == "ssh":
            _say(queue, bridge_name, bot, entry["room"],
                 f"{address}\n{_line({'step': 'address', 'id': ask_id, 'ssh': entry.get('ssh')})}")
        elif entry.get("mode") == "dir":
            secret = secrets.randbits(256)
            _save(queue, bridge_name, ask_id, lambda value: value.update(secret=format(secret, "x")))
            body = {"step": "dh", "id": ask_id, "dh": _public(secret)}
            if entry["role"] == "asker":
                body.update(dir=entry.get("dir"), via=entry.get("via"))
            _say(queue, bridge_name, bot, entry["room"], f"{address}\n{_line(body)}")
            _dir_step(queue, bridge_name, bot, ask_id)
    except (Refused, OSError, ValueError, KeyError) as exc:
        _failed(queue, bridge_name, bot, ask_id, str(exc))
    return True


def _connect_ssh(queue: Path, bridge_name: str, bot, entry: Mapping[str, object], ask_id: str, destination: str) -> None:
    from . import peering
    if not destination or destination.startswith("-") or any(c.isspace() for c in destination):
        raise ValueError(f"{destination!r} is not an SSH destination")
    try:
        record = peering.connect_ssh(queue, destination, alias=str(entry.get("peer_name") or "") or None)
    except Refused as exc:
        raise Refused(exc.code, f"{exc}. To try by hand on {link.node_name(queue)}: reins link connect {destination}") \
            from None
    _done(queue, bridge_name, bot, ask_id, f"Paired directly with {record['alias']} over SSH.")


def _dir_step(queue: Path, bridge_name: str, bot, ask_id: str) -> None:
    """Both numbers known on the asking side: offer the pairing in the directory and say where."""
    from . import peering
    entry = link.load_rooms(queue, bridge_name)["asks"].get(ask_id) or {}
    if entry.get("role") != "asker" or not entry.get("secret") or not entry.get("theirs") or entry.get("pair"):
        return
    key = _key(int(str(entry["secret"]), 16), str(entry["theirs"]), ask_id)
    record, _ = peering.invite_dir(queue, str(entry["dir"]), alias=str(entry.get("peer_name") or "") or None,
                                   via=entry.get("via") or None, key=key)
    _save(queue, bridge_name, ask_id, lambda value: value.update(pair=record["pair"]))
    _say(queue, bridge_name, bot, entry["room"],
         f"/m@{entry.get('peer_bot')}\n{_line({'step': 'offer', 'id': ask_id, 'pair': record['pair']})}")


def _join(queue: Path, bridge_name: str, bot, ask_id: str, pair: str) -> None:
    from . import peering
    entry = link.load_rooms(queue, bridge_name)["asks"].get(ask_id) or {}
    if not entry.get("secret") or not entry.get("theirs") or not entry.get("dir"):
        raise ValueError("the pairing numbers did not both arrive")
    key = _key(int(str(entry["secret"]), 16), str(entry["theirs"]), ask_id)
    record = peering.join_dir(queue, str(entry["dir"]), linkwire.pair_code(pair, key),
                              alias=str(entry.get("peer_name") or "") or None, via=entry.get("via") or None)
    _done(queue, bridge_name, bot, ask_id, f"Paired directly with {record['alias']} through {entry['dir']}.")


def _done(queue: Path, bridge_name: str, bot, ask_id: str, text: str) -> None:
    entry = _save(queue, bridge_name, ask_id, lambda value: value.update(done=True, secret=None))
    _say(queue, bridge_name, bot, entry["room"], f"{text} Messages between the two now go directly; the group stays "
                                                  "the way round when the direct link is down.")


def _failed(queue: Path, bridge_name: str, bot, ask_id: str, reason: str) -> None:
    entry = _save(queue, bridge_name, ask_id, lambda value: value.update(done=True, secret=None))
    if entry:
        _say(queue, bridge_name, bot, entry["room"], f"The direct pairing with {entry.get('peer_name')} did not work: "
                                                      f"{reason}. Until it does, messages go through this group.")
