"""Group resources: the rules, topic memories and shared files every machine in a group keeps a copy of
(docs/design/bridges.md, section 20).

The original of each version is a file message in the group's resources topic; its message number is the
version, the same on every machine. Each machine's bot saves what it sees under ``link/resources/<room>/``,
and sessions read that copy. Runs inside ``_bridge-sync`` (receiving, posting) and the CLI (reading, queueing).
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import time
from pathlib import Path
from typing import Mapping, Optional

from ..store import layout, link
from ..store import records as queue_store
from . import chat

TOPIC_TITLE = "群资源"
RULES = "rules"
MEMORY = "memory"        # `reins group put memory`: the sender's topic's memory, topic-<id>
SIZE_LIMIT = 1024 * 1024
VERSIONS_KEPT = 20
OFFER_LIMIT = 20         # resources sent again for one greeting
TAG = "reins-resource "
HEAD = re.compile(r"^#(?:群资源|资源|reins_resource)\s+(\S+)")
NAME = re.compile(r"^[^\W_.][\w.\-]{0,63}$")
APPROVALS = ("同意", "批准", "approve", "approved", "/approve", "yes", "ok", "好")


def valid_name(name: str) -> bool:
    return bool(NAME.match(name)) and ".." not in name


def memory_name(topic: object) -> str:
    return f"topic-{topic}"


def _directory(queue: Path, room: object) -> Path:
    return layout.link_root(queue) / "resources" / str(room).replace("-", "m")


def index(queue: Path, room: object) -> dict[str, list[dict[str, object]]]:
    """name -> its versions, oldest first: version, sha256, by, at, approved, file (relative), size."""
    try:
        record = json.loads((_directory(queue, room) / "index.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    names = record.get("names") if isinstance(record, dict) else None
    return {str(key): [item for item in value if isinstance(item, dict)] for key, value in (names or {}).items()
            if isinstance(value, list)}


def _save(queue: Path, room: object, names: Mapping[str, list[dict[str, object]]]) -> None:
    directory = _directory(queue, room)
    queue_store.private_directory(directory.parent)
    queue_store.private_directory(directory)
    queue_store.write_request(directory / "index.json", {"schema": "reins.resources/1", "room": room, "names": names})


def path_of(queue: Path, room: object, entry: Mapping[str, object]) -> Path:
    return _directory(queue, room) / str(entry["file"])


def current(queue: Path, room: object, name: str, *, approved: bool = True) -> Optional[dict[str, object]]:
    """The newest version of ``name``; for the rules, the newest one the person approved (``approved``)."""
    versions = index(queue, room).get(name) or []
    if approved and name == RULES:
        versions = [item for item in versions if item.get("approved")]
    return versions[-1] if versions else None


def held(queue: Path, room: object) -> dict[str, int]:
    """name -> newest version this machine has, for a greeting."""
    return {name: int(versions[-1]["version"]) for name, versions in index(queue, room).items() if versions}


def store(queue: Path, room: object, name: str, version: int, data: bytes, *, by: str, approved: bool) -> bool:
    """Keep one version; False when it was there already."""
    guard = link.lock(queue)
    try:
        names = index(queue, room)
        versions = names.get(name) or []
        if any(int(item.get("version") or 0) == version for item in versions):
            return False
        digest = hashlib.sha256(data).hexdigest()
        # The same words the person approved before stay approved when they come again (a copy, a resend).
        approved = approved or any(item.get("sha256") == digest and item.get("approved") for item in versions)
        relative = f"files/{version}.txt"
        target = _directory(queue, room) / relative
        queue_store.private_directory(target.parent.parent)
        queue_store.private_directory(target.parent)
        temporary = target.with_name(f".{target.name}.part")
        temporary.write_bytes(data)
        temporary.replace(target)
        versions.append({"version": version, "sha256": digest, "by": by, "at": time.time(), "approved": approved,
                         "file": relative, "size": len(data)})
        versions.sort(key=lambda item: int(item.get("version") or 0))
        for old in versions[:-VERSIONS_KEPT]:
            (_directory(queue, room) / str(old["file"])).unlink(missing_ok=True)
        names[name] = versions[-VERSIONS_KEPT:]
        _save(queue, room, names)
        return True
    finally:
        queue_store.release_owner_lock(guard, remove=False)


# Receiving (in _bridge-sync) -----------------------------------------------------------------------------------

def is_resource(item: Mapping[str, object]) -> bool:
    return bool(item.get("files")) and bool(HEAD.match(str(item.get("text") or "")))


def _meta(text: str) -> dict[str, object]:
    for line in text.splitlines()[1:]:
        if line.startswith(TAG):
            try:
                meta = json.loads(line[len(TAG):])
            except ValueError:
                return {}
            return meta if isinstance(meta, dict) else {}
    return {}


def receive(queue: Path, bridge_name: str, bot, me: str, accepted: Mapping[str, object], item: Mapping[str, object],
            *, person: bool) -> None:
    """A resource file posted in the group: keep it. The person's own rules count as approved; a machine's wait
    for the person, unless it is a copy of an approved version that machine sends again for a newcomer."""
    from . import rooms
    room, text = item["room"], str(item.get("text") or "")
    name = HEAD.match(text).group(1)  # type: ignore[union-attr]
    meta = _meta(text)
    version = item.get("message_id")
    entry = next((entry for entry in item.get("files") or [] if entry.get("kind") == "document"), None)
    if not valid_name(name) or entry is None or not isinstance(version, int):
        rooms._alert(queue, bridge_name, f"resource-{version}", f"a resource in the group was not kept: {name!r} is "
                     "not a usable name, or it is not a document")
        return
    if int(entry.get("size") or 0) > SIZE_LIMIT:
        _answer(queue, bridge_name, bot, room, item, f"Not kept: the resource {name} is over 1 MB.", person)
        return
    target = link.attachments_dir(queue, bridge_name) / f"in-{me}-{item['update']}" / "resource.txt"
    try:
        if not target.is_file():
            bot.download(str(entry["ref"]), target)
        data = target.read_bytes()
        data.decode("utf-8")
    except chat.ChatError as exc:
        if not exc.permanent:
            raise
        rooms._alert(queue, bridge_name, f"resource-{version}", f"the resource {name} could not be fetched: {exc}")
        return
    except UnicodeDecodeError:
        _answer(queue, bridge_name, bot, room, item, f"Not kept: the resource {name} is not UTF-8 text.", person)
        return
    except OSError as exc:  # a full or unwritable disk: this copy is lost, the next greeting offers it again
        rooms._alert(queue, bridge_name, f"resource-{version}", f"the resource {name} could not be saved: {exc}")
        return
    finally:
        shutil.rmtree(target.parent, ignore_errors=True)
    if len(data) > SIZE_LIMIT:
        return
    by = "the person" if person else f"@{item.get('sender_name')}"
    approved = person or name != RULES or bool(meta.get("copy_of") and meta.get("approved"))
    if store(queue, room, name, version, data, by=str(meta.get("by") or by), approved=approved) and person:
        _answer(queue, bridge_name, bot, room, item, f"Kept as the group resource {name}, version {version}.", person)


def _answer(queue: Path, bridge_name: str, bot, room: object, item: Mapping[str, object], text: str,
            person: bool) -> None:
    """One machine answers the person about a resource: the one that answers General."""
    from . import rooms
    if person and rooms.owns_general(queue, bridge_name, room):
        rooms.post(queue, bridge_name, bot, room, text, item.get("message_id"))


def approve(queue: Path, bridge_name: str, accepted: Mapping[str, object], item: Mapping[str, object]) -> bool:
    """The person answering a version of the rules with "同意" (or approve): it takes effect. Whether it was.

    A reply to the file names the version. A plain yes in the resources topic does too while one version is
    waiting: people say it there rather than quote the file."""
    room, reply_to = item["room"], item.get("reply_to")
    if str(item.get("text") or "").strip().lower() not in APPROVALS:
        return False
    own_topic = accepted.get("resources_topic")
    guard = link.lock(queue)
    try:
        names = index(queue, room)
        versions = names.get(RULES) or []
        entry = next((entry for entry in versions if entry.get("version") == reply_to), None)
        if entry is None and own_topic is not None and own_topic in (item.get("topic"), reply_to):
            waiting = [entry for entry in versions if not entry.get("approved")]
            entry = waiting[0] if len(waiting) == 1 else None
        if entry is None or entry.get("approved"):
            return False
        entry["approved"] = True
        _save(queue, room, names)
        return True
    finally:
        queue_store.release_owner_lock(guard, remove=False)


def pointers(queue: Path, room: object, topic: object) -> str:
    """Where a session finds the group's rules and its topic's memory: a line for the text it gets."""
    parts = []
    rules_entry = current(queue, room, RULES)
    if rules_entry is not None:
        parts.append(f"Group rules (read before acting): {path_of(queue, room, rules_entry)}")
    memory = current(queue, room, memory_name(topic)) if topic is not None else None
    if memory is not None:
        parts.append(f"this topic's memory: {path_of(queue, room, memory)}")
    return "; ".join(parts)


def offer(queue: Path, bridge_name: str, room: object, theirs: Mapping[str, int]) -> None:
    """A machine greeted this one with the resources it holds: send again what it lacks or has older."""
    sent = 0
    for name, versions in sorted(index(queue, room).items()):
        if not versions or int(theirs.get(name) or 0) >= int(versions[-1]["version"]) or sent >= OFFER_LIMIT:
            continue
        entry = (current(queue, room, name) or versions[-1]) if name == RULES else versions[-1]
        queue_post(queue, bridge_name, room, name, path_of(queue, room, entry), by=str(entry.get("by") or ""),
                   copy_of=int(entry["version"]), approved=bool(entry.get("approved")))
        sent += 1


# Posting ---------------------------------------------------------------------------------------------------------

def queue_post(queue: Path, bridge_name: str, room: object, name: str, source: Path, *, by: str,
               copy_of: Optional[int] = None, approved: bool = False) -> None:
    """Put a resource in the bridge's outbox; _bridge-sync posts it in the group's resources topic."""
    stamp = time.time_ns()
    copy = link.attachments_dir(queue, bridge_name) / f"out-resource-{stamp}" / f"{name}.md"
    copy.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, copy)
    record = {"kind": "resource", "room": room, "name": name, "path": str(copy), "by": by}
    if copy_of is not None:
        record.update(copy_of=copy_of, approved=approved)
    link.spool_write(link.outbox(queue, bridge_name), f"k-resource-{stamp}.json",
                     json.dumps(record, ensure_ascii=False).encode("utf-8"))


def publish(queue: Path, bridge_name: str, bot, identity: str, record: Mapping[str, object]) -> None:
    """Post one queued resource, then keep it here too: a bot never receives its own messages."""
    from . import rooms
    room, name, path = record["room"], str(record["name"]), Path(str(record["path"]))
    state = link.load_rooms(queue, bridge_name)
    accepted = state["rooms"].get(rooms._key(room)) or {}
    topic = accepted.get("resources_topic")
    if topic is None and accepted.get("forum") and accepted.get("admin"):
        topic = bot.create_topic(room, TOPIC_TITLE)
        rooms._update(queue, bridge_name, lambda value: value["rooms"].get(rooms._key(room), {}).setdefault(
            "resources_topic", topic))
    meta = {"name": name, "by": record.get("by")}
    if record.get("copy_of") is not None:
        meta.update(copy_of=record["copy_of"], approved=bool(record.get("approved")))
    caption = f"#{TOPIC_TITLE} {name}\n{TAG}{json.dumps(meta, ensure_ascii=False, separators=(',', ':'))}"
    try:
        version = bot.upload(room, path, caption, None, topic)
    except chat.ChatError as exc:
        if topic is None or exc.status != 400 or "thread" not in str(exc).lower():
            raise
        rooms._update(queue, bridge_name, lambda value: value["rooms"].get(rooms._key(room), {}).pop(
            "resources_topic", None))  # the topic is gone: the next one makes a new one
        raise
    approved = name != RULES or bool(record.get("copy_of") and record.get("approved"))
    store(queue, room, name, int(version), path.read_bytes(), by=str(record.get("by") or ""), approved=approved)
    shutil.rmtree(path.parent, ignore_errors=True)
