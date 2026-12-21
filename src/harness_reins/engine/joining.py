"""Joining with a join code: one main machine pairs with every machine started from one image
(docs/design/link-join.md).

The main machine (``reins link connect --dir DIR --standing``) puts a signed offer in
``DIR/join-<id>/`` and, every tower round, accepts the requests other machines leave in
its ``requests/``. A machine with ``link/join.json`` that is not the template itself leaves
one such request and from then on is paired like any other shared-directory pair: its
mailbox is ``DIR/<pair>/`` and its key is worked out from the join code, so nothing secret
is ever written to the shared directory.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import time
import uuid
from pathlib import Path
from typing import Mapping, Optional

from ..core import linkwire, results
from ..core.messages import Refused
from ..store import link
from ..store import records as queue_store
from . import peering

CODE_ENV = "REINS_LINK_CODE"
DIR_ENV = "REINS_LINK_DIR"
NAME_ENV = "REINS_NODE_NAME"
STANDING_SCHEMA = "reins.standing/1"
JOIN_SCHEMA = "reins.join/1"
REQUESTS_PER_ROUND = 20
QUARANTINE = "join-requests"


def _write(path: Path, data: bytes) -> None:
    """A new file another machine may read at any moment: a temporary name, then a rename."""
    temporary = path.with_name(f".tmp-{uuid.uuid4().hex}-{path.name}")
    try:
        with open(temporary, "xb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise


def _read(path: Path) -> Optional[bytes]:
    """A file someone else may have put in the shared directory: a regular one of a mailbox file's size, or None.

    Anything else (a FIFO that would block the tower, a device, something huge) is not read. Opened without
    blocking and checked on the open file, so it cannot be swapped between the check and the read. A missing file
    raises FileNotFoundError.
    """
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > linkwire.FILE_LIMIT:
            return None
        chunks, size = [], 0
        while size <= linkwire.FILE_LIMIT:
            chunk = os.read(descriptor, 65536)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        return b"".join(chunks) if size <= linkwire.FILE_LIMIT else None
    finally:
        os.close(descriptor)


def _status(queue: Path, state: str, error: Optional[str] = None, **extra: object) -> None:
    record: dict[str, object] = {"state": state, "at": results.timestamp(time.time()), **extra}
    if error:
        record["error"] = error
    earlier = {key: value for key, value in link.load_join_status(queue).items() if key != "at"}
    if earlier != {key: value for key, value in record.items() if key != "at"}:  # not a write every round
        try:
            link.save_join_status(queue, record)
        except OSError:
            pass


def _directory(directory: str) -> Path:
    base = Path(directory).expanduser()
    if not base.is_dir():
        raise Refused("invalid_record", f"{directory} is not a directory on this machine")
    return base.absolute()


# The main machine ---------------------------------------------------------------------

def stand(queue: Path, directory: str, *, wake: str = "resume") -> str:
    """Open (or renew) the join code for ``directory``; the code. A renewed code ends the old one."""
    if wake not in linkwire.WAKE_MODES:
        raise Refused("invalid_record", f"--wake must be one of {', '.join(linkwire.WAKE_MODES)}")
    if link.load_join(queue) is not None:
        raise Refused("invalid_record", "this machine joins with a join code itself (link/join.json); the main "
                                        "machine is another one")
    base = _directory(directory)
    node = peering._node(queue)
    join, key = linkwire.new_join_id(), linkwire.new_key()
    root = base / f"join-{join}"
    (root / "requests").mkdir(parents=True)
    _write(root / "offer.json",
           linkwire.canonical(linkwire.signed(key, linkwire.hello(node, link.node_name(queue), join=join))))
    guard = link.lock(queue)
    try:
        earlier = link.load_standing(queue)
        link.save_standing(queue, {"schema": STANDING_SCHEMA, "join": join, "key": key, "path": str(root),
                                   "dir": str(base), "wake": wake, "at": results.timestamp(time.time())})
    finally:
        queue_store.release_owner_lock(guard, remove=False)
    if earlier is not None:
        _remove_offer(earlier)
    return linkwire.join_code(join, key)


def _remove_offer(standing: Mapping[str, object]) -> None:
    root = Path(str(standing.get("path") or ""))
    if root.name == f"join-{standing.get('join')}" and linkwire.is_join_id(standing.get("join")):
        shutil.rmtree(root, ignore_errors=True)


def stop(queue: Path) -> Optional[str]:
    """Take back the join code: nobody new can join. Machines that joined stay paired. Its directory, or None."""
    guard = link.lock(queue)
    try:
        standing = link.load_standing(queue)
        link.remove_standing(queue)
    finally:
        queue_store.release_owner_lock(guard, remove=False)
    if standing is None:
        return None
    _remove_offer(standing)
    return str(standing.get("dir"))


def _numbered(queue: Path, rule: str) -> str:
    """The name ``rule`` gives: the smallest free ``{n}``, or the name itself (``-2`` and on while taken)."""
    if "{n}" not in rule:
        return peering._free_alias(queue, rule, None)
    before, after = rule.split("{n}")
    number = 1
    while True:
        digits = str(number)
        name = linkwire.validate_alias(before[:32 - len(digits) - len(after)] + digits + after)
        if link.load_peer(queue, name) is None and link.load_bridge(queue, name) is None:
            return name
        number += 1


def _checked_request(data: Optional[bytes], key: str, join: str, pair: str) -> Optional[dict[str, object]]:
    """A request signed with the pair's key worked out from the join code, or None."""
    if data is None or not linkwire.is_pair_id(pair):
        return None
    try:
        record = json.loads(data.decode("utf-8"))
    except (UnicodeError, ValueError, RecursionError):
        return None
    if not isinstance(record, dict) or record.get("schema") != linkwire.LINK_SCHEMA or record.get("kind") != "join":
        return None
    if record.get("pair") != pair or record.get("join") != join or not linkwire.verify(linkwire.pair_key(key, pair), record):
        return None
    if not linkwire.is_node_id(record.get("node")) or not isinstance(record.get("rule"), str):
        return None
    try:
        linkwire.check_rule(str(record["rule"]))
    except Refused:
        return None
    return record


def _admit(queue: Path, standing: Mapping[str, object], record: Mapping[str, object], pair: str) -> Optional[str]:
    protocol, features = linkwire.agree(record)
    guard = link.lock(queue)
    try:
        current = link.load_standing(queue)
        if current is None or current.get("join") != standing.get("join"):
            return None  # the code was renewed or ended meanwhile: the request goes with it
        node = link.node_id(queue)
        if record["node"] == node or any(peer.get("pair") == pair for peer in link.peers(queue)):
            return None  # its own offer, or a request already taken
        kept = peering._replace(queue, str(record["node"]))  # the same machine again: it lost its side
        alias = kept or _numbered(queue, str(record["rule"]))
        peer = peering._record(alias=alias, node=str(record["node"]), pair=pair,
                               key=linkwire.pair_key(str(standing["key"]), pair), protocol=protocol, features=features,
                               transport="dir", role="dir", state="active", wake=str(standing.get("wake") or "resume"),
                               path=str(Path(str(standing["path"])).parent / pair), join=standing["join"])
        link.save_peer(queue, peer)
        welcome = linkwire.wrap(peer, node, "welcome", {"name": alias, "at": time.time()})
        link.spool_write(link.outbox(queue, alias), f"w-{int(time.time() * 1000)}.json", linkwire.encode(welcome))
        return alias
    finally:
        queue_store.release_owner_lock(guard, remove=False)


def accept(queue: Path) -> list[str]:
    """Tower hook on the main machine: pair with each machine that asked; the names they got."""
    standing = link.load_standing(queue)
    if standing is None:
        return []
    requests = Path(str(standing["path"])) / "requests"
    try:
        names = sorted(path.name for path in requests.iterdir()
                       if path.name.endswith(".json") and not path.name.startswith("."))[:REQUESTS_PER_ROUND]
    except OSError:
        _status(queue, "standing", f"the shared directory {requests.parent} is not there",
                hint="is the shared directory mounted on this machine?")
        return []
    accepted = []
    for name in names:
        path = requests / name
        try:
            data = _read(path)
        except FileNotFoundError:
            continue
        except OSError:
            data = None
        pair = name[:-len(".json")]
        record = _checked_request(data, str(standing["key"]), str(standing["join"]), pair)
        alias = None
        try:
            alias = _admit(queue, standing, record, pair) if record is not None else None
        except Refused as exc:
            record, reason = None, str(exc)
        else:
            reason = "it is not signed with the join code"
        if record is None:
            link.spool_write(link.quarantine(queue, QUARANTINE), f"{int(time.time() * 1000)}-{name}", data or b"")
            guard = link.lock(queue)
            try:
                link.save_alert(queue, f"join:{name}", {"at": results.timestamp(time.time()), "kind": "link",
                                                        "thread": None, "from": "a join request",
                                                        "to": "this machine",
                                                        "reason": f"a join request was set aside: {reason}"})
            finally:
                queue_store.release_owner_lock(guard, remove=False)
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        if alias:
            accepted.append(alias)
    _status(queue, "standing")
    return accepted


# A machine started from an image -------------------------------------------------------

def prepare(queue: Path, directory: str, code: Optional[str], *, rule: Optional[str] = None,
            name: Optional[str] = None, wake: str = "resume") -> list[str]:
    """``--on-start``: make this machine a template. Unpairs it (telling the others); the machines it unpaired."""
    if code:
        linkwire.parse_join_code(code)
    if rule:
        linkwire.check_rule(rule)
    if name:
        linkwire.validate_alias(name)
    if wake not in linkwire.WAKE_MODES:
        raise Refused("invalid_record", f"--wake must be one of {', '.join(linkwire.WAKE_MODES)}")
    if link.load_standing(queue) is not None:
        raise Refused("invalid_record", "this machine hands out a join code; a template cannot be the main machine "
                                        "too (reins link remove --standing first)")
    bridges = link.bridges(queue)
    if bridges:
        raise Refused("invalid_record", "every copy of the image would poll the same chat bot; remove the bridge "
                                        f"first: reins bridge remove {bridges[0]['name']}")
    base = Path(directory).expanduser().absolute()
    unpaired = []
    for peer in link.peers(queue):
        peering.remove(queue, str(peer["alias"]))
        unpaired.append(str(peer["alias"]))
    guard = link.lock(queue)
    try:
        for kind in ("outbox", "inbound"):
            shutil.rmtree(link.layout.link_root(queue) / kind, ignore_errors=True)
        link.forget_node(queue)
        link.save_join(queue, {"schema": JOIN_SCHEMA, "dir": str(base), "code": code or None, "rule": rule or None,
                               "name": name or None, "wake": wake, "template_host": linkwire.host_name(),
                               "at": results.timestamp(time.time())})
    finally:
        queue_store.release_owner_lock(guard, remove=False)
    _status(queue, "template")
    return unpaired


def _read_offer(root: Path, key: str, join: str) -> Optional[dict[str, object]]:
    try:
        data = _read(root / "offer.json")
    except FileNotFoundError:
        return None
    if data is None:
        return None
    try:
        record = json.loads(data.decode("utf-8"))
    except (UnicodeError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("join") != join or not linkwire.verify(key, record):
        return None
    try:
        return linkwire.check_hello(record, "hello")
    except Refused:
        return None


def join(queue: Path) -> Optional[str]:
    """Tower hook on a machine with ``link/join.json``: ask once; the name it gave the main machine, if it asked."""
    config = link.load_join(queue)
    if config is None:
        return None
    if config.get("template_host") == linkwire.host_name():
        _status(queue, "template")
        return None
    directory = os.environ.get(DIR_ENV, "").strip() or str(config.get("dir") or "")
    code = os.environ.get(CODE_ENV, "").strip() or str(config.get("code") or "")
    if not code:
        _status(queue, "waiting", f"there is no join code: set {CODE_ENV}, or give --code with --on-start")
        return None
    try:
        join_id, key = linkwire.parse_join_code(code)
    except Refused as exc:
        _status(queue, "waiting", str(exc))
        return None
    joined = next((peer for peer in link.peers(queue) if peer.get("join") == join_id), None)
    if joined is not None:
        _status(queue, "joined", alias=joined["alias"], known_as=joined.get("known_as"))
        return None
    base = Path(directory).expanduser()
    if not base.is_dir():
        _status(queue, "waiting", f"the shared directory {directory} is not there: is it mounted, "
                                  f"and is {DIR_ENV} right for this machine?")
        return None
    base = base.absolute()
    root = base / f"join-{join_id}"
    offer = _read_offer(root, key, join_id)
    if offer is None:
        _status(queue, "waiting", f"no offer for this join code in {directory}: the main machine has a new code "
                                  "now, or the code is mistyped")
        return None
    try:
        protocol, features = linkwire.agree(offer)
        rule = linkwire.fill_host(os.environ.get(NAME_ENV, "").strip() or str(config.get("rule") or "")
                                  or linkwire.DEFAULT_RULE)
        node = peering._node(queue)
        if offer["node"] == node:
            raise Refused("invalid_record", "the join code is this machine's own")
        pair = linkwire.new_pair_id()
        pair_key = linkwire.pair_key(key, pair)
        (base / pair).mkdir(exist_ok=True)
        request = linkwire.signed(pair_key, dict(linkwire.hello(node, link.node_name(queue), pair=pair, join=join_id,
                                                                rule=rule), kind="join"))
        _write(root / "requests" / f"{pair}.json", linkwire.canonical(request))  # first: a lost request is asked again
        guard = link.lock(queue)
        try:
            kept = peering._replace(queue, str(offer["node"]))
            alias = peering._free_alias(queue, str(config.get("name") or kept or linkwire.alias_from(str(offer["name"]))),
                                        None)
            link.save_peer(queue, peering._record(
                alias=alias, node=str(offer["node"]), pair=pair, key=pair_key, protocol=protocol, features=features,
                transport="dir", role="dir", state="active", wake=str(config.get("wake") or "resume"),
                path=str(base / pair), join=join_id))
        finally:
            queue_store.release_owner_lock(guard, remove=False)
    except (Refused, OSError) as exc:
        _status(queue, "waiting", str(exc))
        return None
    _status(queue, "joined", alias=alias, known_as=None)
    return alias


def welcomed(queue: Path, alias: str, body: Mapping[str, object]) -> None:
    """The main machine said what it calls this one."""
    name = body.get("name")
    try:
        name = linkwire.validate_alias(name)
    except Refused:
        return
    guard = link.lock(queue)
    try:
        peer = link.load_peer(queue, alias)
        if peer is not None and peer.get("join") and peer.get("known_as") != name:
            link.save_peer(queue, dict(peer, known_as=name))
    finally:
        queue_store.release_owner_lock(guard, remove=False)


def step(queue: Path) -> None:
    """Tower hook: both sides, whichever applies. Never raises: joining must not stop the tower."""
    for hook in (accept, join):
        try:
            hook(queue)
        except Exception as exc:  # noqa: BLE001 - a broken shared directory must not stop callbacks
            _status(queue, "waiting", f"{type(exc).__name__}: {exc}")


def problem(queue: Path) -> Optional[str]:
    status = link.load_join_status(queue)
    return str(status["error"]) if status.get("error") else None
