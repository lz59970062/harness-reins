"""Antigravity CLI shared local server (`agy server` / `--server`, agy 1.6+).

With ``agy server`` running, multiple interactive CLI clients attach to one
shared local Language Server and share live conversation state without forking.
Unlike standalone ``agy`` windows (where the TUI process holds
``presence/<id>.lock``), a conversation open on the shared server has its
presence lock held by the ``agy server`` process itself.

Reins delivers every Antigravity callback and message directly through
``agy server`` by attaching a short-lived ``agy --server --resume <id>
--prompt-interactive=...`` client in a PTY:
- Payloads are written to private ``0o600`` files under ``<queue>/agy-prompts/``
  so secrets and task details never appear on process command lines.
- When an interactive window is already open on the shared server, the new turn
  renders live in that window (and queues cleanly if another turn is busy).
- When the conversation is closed, Reins ensures ``agy server`` is running and
  delivers through it so the user can open the conversation in ``reins tui`` or
  ``agy --server`` at any time.
- When a conversation is open in an external standalone ``--no-server`` window
  (or the presence lock holder cannot be confirmed to be ``agy server``), Reins
  never writes concurrently and waits for that window to close or reconnect via
  ``agy --server``.
"""

from __future__ import annotations

import codecs
import errno
import os
import re
import select
import shutil
import stat
import struct
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import NamedTuple, Optional

from ...system import files as private_files
from . import adapter as agy_adapter
from . import session as agy_session

HOST_SERVER = "agy-server"
PUBLISHED_RETURN_CODE = 120  # Delivery worker: submitted to agy server; awaiting ACK (no automatic replay).
PUBLISHED_REASON = "delivered to the Antigravity shared server; awaiting ACK (no automatic replay)"

STATUS_TIMEOUT_SECONDS = 5.0
START_TIMEOUT_SECONDS = 30.0
START_POLL_SECONDS = 5.0
SUBMISSION_TIMEOUT_SECONDS = 25.0
IDLE_WITHOUT_ACK_GRACE_SECONDS = 15.0
AFTER_ACK_GRACE_SECONDS = 0.3
PROMPT_PRUNE_AGE_SECONDS = 86400.0

UNTRUSTED_MARKERS = (
    "Do you trust the contents of this project?",
    "Yes, I trust this folder",
)
AUTH_REQUIRED_MARKERS = ("Run /login", "You are not signed in")
ACTIVE_MARKERS = ("esc to cancel", "Working...", "Running command")
IDLE_MARKER = "? for shortcuts"
APPROVAL_MARKERS = (
    "Allow once",
    "Always allow",
    "Do you want to run",
    "Permission required",
    "Allow command",
    "Approve command",
)

# Per-delivery / worker-internal variables that must NEVER leak into `agy server` or its child clients.
_DROPPED_INTERNAL_ENV = frozenset({
    "REINS_RESUMED_TARGET",
    "CODEX_LONG_TASK_DELIVERY_LOCK_FD",
    "CODEX_LONG_TASK_DELIVERY_LOCK_FDS",
})

_ANSI_RE = re.compile(rb"\x1b\[[0-9;?]*[0-9A-Za-z@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()#][0-9A-Za-z]")
_SUPPORT_CACHE: dict[tuple[str, Optional[float]], bool] = {}

Run = Callable[..., "subprocess.CompletedProcess[str]"]


class ServerStatus(NamedTuple):
    running: bool
    pid: Optional[int]
    address: Optional[str]
    version: Optional[str]
    active_turns: int


class ServerDeliveryBlocked(RuntimeError):
    """Pre-submission block on ``agy server`` delivery (never falls back to standalone ``agy -p``)."""


def supported_platform() -> bool:
    """Whether this OS supports ``agy server`` PTY delivery and presence lock inspection."""
    return os.name != "nt"


def launch_environment(environment: Mapping[str, str]) -> dict[str, str]:
    """Clean environment for ``agy server`` and ``agy --server`` child processes.

    Drops every per-conversation Antigravity marker/credential and every
    per-delivery Reins worker variable (such as ``REINS_RESUMED_TARGET`` and
    delivery lock FDs) so a shared server is never poisoned for later sessions.
    """
    dropped = frozenset(agy_adapter.AGY_SESSION_ENV_NAMES) | _DROPPED_INTERNAL_ENV
    clean = {key: value for key, value in environment.items() if key not in dropped}
    if hasattr(os, "getuid"):
        runtime = clean.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        if os.path.isdir(runtime):
            clean.setdefault("XDG_RUNTIME_DIR", runtime)
            bus = os.path.join(runtime, "bus")
            if os.path.exists(bus):
                clean.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={bus}")
    return clean


def scoped(argv: list[str], environment: Mapping[str, str]) -> list[str]:
    """Run ``agy server start`` in its own systemd user scope on Linux so it survives Reins service restarts."""
    if not sys.platform.startswith("linux") or not environment.get("XDG_RUNTIME_DIR"):
        return argv
    systemd_run = shutil.which("systemd-run", path=environment.get("PATH"))
    if systemd_run is None:
        return argv
    return [
        systemd_run, "--user", "--scope", "--quiet", "--collect", "--no-ask-password",
        "--description=Antigravity shared CLI server started by Harness Reins", "--", *argv,
    ]


def _modified(path: str) -> Optional[float]:
    try:
        return os.stat(path).st_mtime
    except OSError:
        return None


def supports_server(environment: Mapping[str, str] = os.environ, *, run: Run = subprocess.run) -> bool:
    """Whether the installed ``agy`` binary supports ``agy server`` (1.6.0+); cached per binary mtime."""
    if not supported_platform():
        return False
    found = agy_session.discover_executable(environment)
    if found is None:
        return False
    key = (found.path, _modified(found.path))
    if key not in _SUPPORT_CACHE:
        try:
            result = run(
                [found.path, "server", "--help"],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=STATUS_TIMEOUT_SECONDS, env=launch_environment(environment), check=False,
            )
            output = (result.stdout or "") + "\n" + (result.stderr or "")
            _SUPPORT_CACHE[key] = result.returncode == 0 and "start" in output and "status" in output
        except (OSError, subprocess.TimeoutExpired):
            return False
    return _SUPPORT_CACHE[key]


def parse_server_status(output: str) -> ServerStatus:
    """Parse the text printed by ``agy server status``."""
    running = False
    pid: Optional[int] = None
    address: Optional[str] = None
    version: Optional[str] = None
    active_turns = 0
    for line in output.splitlines():
        head, sep, tail = line.partition(":")
        if not sep:
            continue
        key = head.strip().lower()
        value = tail.strip()
        if key == "status":
            running = value.lower() == "running"
        elif key == "pid":
            try:
                parsed = int(value)
                if parsed > 0:
                    pid = parsed
            except ValueError:
                pass
        elif key == "address" and value:
            address = value
        elif key == "version" and value:
            version = value
        elif key == "active turns":
            try:
                active_turns = max(0, int(value))
            except ValueError:
                pass
    if not running:
        return ServerStatus(False, None, None, None, 0)
    return ServerStatus(True, pid, address, version, active_turns)


def server_status(environment: Mapping[str, str] = os.environ, *, run: Run = subprocess.run) -> ServerStatus:
    """Current state of the local ``agy server``; inactive on any error."""
    if not supported_platform():
        return ServerStatus(False, None, None, None, 0)
    found = agy_session.discover_executable(environment)
    if found is None:
        return ServerStatus(False, None, None, None, 0)
    try:
        result = run(
            [found.path, "server", "status"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=STATUS_TIMEOUT_SECONDS, env=launch_environment(environment), check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ServerStatus(False, None, None, None, 0)
    if result.returncode != 0:
        return ServerStatus(False, None, None, None, 0)
    return parse_server_status(result.stdout or "")


def ensure_server(environment: Mapping[str, str] = os.environ, *, run: Run = subprocess.run,
                  sleep: Callable[[float], None] = time.sleep,
                  now: Callable[[], float] = time.monotonic) -> Optional[ServerStatus]:
    """Ensure the shared local ``agy server`` is running; return its status or None if unavailable."""
    if not supports_server(environment, run=run):
        return None
    status = server_status(environment, run=run)
    if status.running and status.pid is not None:
        return status
    found = agy_session.discover_executable(environment)
    if found is None:
        return None
    clean = launch_environment(environment)
    base_argv = [found.path, "server", "start"]
    argv = scoped(base_argv, clean)
    try:
        # No pipes: a server that daemonizes and keeps them open would hold run() until its timeout.
        returncode = run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         timeout=START_TIMEOUT_SECONDS, env=clean, check=False).returncode
    except OSError:
        return None
    except subprocess.TimeoutExpired:
        returncode = 0  # it may well be up: the status poll below decides
    if returncode != 0 and argv != base_argv:
        try:
            returncode = run(base_argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, timeout=START_TIMEOUT_SECONDS, env=clean,
                             check=False).returncode
        except OSError:
            return None
        except subprocess.TimeoutExpired:
            returncode = 0
    if returncode != 0:
        return None
    deadline = now() + START_POLL_SECONDS
    while True:
        status = server_status(environment, run=run)
        if status.running and status.pid is not None:
            return status
        if now() >= deadline:
            return None
        sleep(0.2)


def presence_holder_pids(conversation: str, environment: Mapping[str, str] = os.environ, *,
                         proc: Path = Path("/proc"), run: Run = subprocess.run) -> Optional[set[int]]:
    """Same-UID PIDs currently holding an open descriptor to ``presence/<conversation>.lock``.

    Returns None when the host cannot inspect open-file holders (callers must
    treat None conservatively as a standalone window).
    """
    path = agy_session.presence_path(conversation, environment)
    if path is None or os.name == "nt":
        return None
    if not path.exists():
        return set()
    target = os.path.realpath(str(path))
    if proc.is_dir() and hasattr(os, "getuid"):
        uid = os.getuid()
        holders: set[int] = set()
        try:
            entries = list(proc.iterdir())
        except OSError:
            return None
        suffix = f"/{path.name}"
        for entry in entries:
            if not entry.name.isdigit():
                continue
            try:
                if entry.stat().st_uid != uid:
                    continue
                fds = list((entry / "fd").iterdir())
            except OSError:
                continue
            for descriptor in fds:
                try:
                    raw_link = os.readlink(descriptor)
                    if raw_link == target or (raw_link.endswith(suffix) and os.path.realpath(raw_link) == target):
                        holders.add(int(entry.name))
                        break
                except OSError:
                    continue
        return holders
    if sys.platform == "darwin" and hasattr(os, "getuid"):
        lsof = shutil.which("lsof", path=environment.get("PATH")) or "/usr/sbin/lsof"
        if not os.path.isfile(lsof):
            return None
        try:
            result = run(
                [lsof, "-u", str(os.getuid()), "-t", "--", target],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=STATUS_TIMEOUT_SECONDS, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if result.returncode == 1 and (result.stderr or "").strip():
            return None  # lsof error/warning rather than cleanly empty result
        if result.returncode not in (0, 1):
            return None
        holders = set()
        for line in (result.stdout or "").splitlines():
            line = line.strip()
            if line.isdigit():
                holders.add(int(line))
        return holders
    return None


def conversation_hosted_by_server(
    conversation: str,
    environment: Mapping[str, str] = os.environ,
    *,
    status: Optional[ServerStatus] = None,
    holders: Optional[set[int]] = None,
    open_now: Optional[bool] = None,
    run: Run = subprocess.run,
) -> bool:
    """Whether ``conversation`` is currently held open exclusively by the running ``agy server``."""
    if not supported_platform() or not agy_session.is_valid_conversation(conversation):
        return False
    # Fast path: flock probe avoids shelling out to `agy server status` for closed conversations.
    if open_now is None:
        open_now = agy_session.window_open(conversation, environment)
    if not open_now:
        return False
    st = status if status is not None else server_status(environment, run=run)
    if not st.running or st.pid is None:
        return False
    pids = holders if holders is not None else presence_holder_pids(conversation, environment, run=run)
    if pids is None:
        return False
    others = pids - {os.getpid()}
    return others == {st.pid}


def standalone_window_open(
    conversation: str,
    environment: Mapping[str, str] = os.environ,
    *,
    status: Optional[ServerStatus] = None,
    holders: Optional[set[int]] = None,
    run: Run = subprocess.run,
) -> bool:
    """Whether an independent ``agy`` process (not ``agy server``) has this conversation open."""
    open_now = agy_session.window_open(conversation, environment)
    if not open_now:
        return False
    return not conversation_hosted_by_server(
        conversation, environment, status=status, holders=holders, open_now=True, run=run
    )


def _split_incomplete_escape(data: bytes) -> tuple[bytes, bytes]:
    """Split off a trailing incomplete ANSI escape sequence so chunk boundaries never corrupt stripping."""
    # Check for an unterminated OSC sequence first so a split ST (`\x1b` before `\`) keeps the whole OSC.
    osc = data.rfind(b"\x1b]")
    if osc >= 0 and len(data) - osc <= 256:
        tail = data[osc:]
        if b"\x07" not in tail[2:] and b"\x1b\\" not in tail[2:]:
            return data[:osc], tail
    esc = data.rfind(b"\x1b")
    if esc < 0 or len(data) - esc > 128:
        return data, b""
    tail = data[esc:]
    if len(tail) == 1:
        return data[:esc], tail
    second = tail[1:2]
    if second == b"[":  # CSI: ends at a byte in 0x40..0x7E
        if any(0x40 <= byte <= 0x7E for byte in tail[2:]):
            return data, b""
        return data[:esc], tail
    if second in (b"(", b")", b"#") and len(tail) < 3:
        return data[:esc], tail
    return data, b""


class _AnsiStreamDecoder:
    """Stateful ANSI stripper + UTF-8 incremental decoder safe across arbitrary ``os.read`` chunk splits."""

    def __init__(self) -> None:
        self._esc_pending = b""
        self._utf8 = codecs.getincrementaldecoder("utf-8")("replace")

    def feed(self, raw: bytes) -> str:
        complete, self._esc_pending = _split_incomplete_escape(self._esc_pending + raw)
        if not complete:
            return ""
        stripped = _ANSI_RE.sub(b"", complete)
        return self._utf8.decode(stripped, final=False)

    def flush(self) -> str:
        tail = self._esc_pending
        self._esc_pending = b""
        stripped = _ANSI_RE.sub(b"", tail)
        return self._utf8.decode(stripped, final=True)


def strip_ansi(data: bytes) -> str:
    return _ANSI_RE.sub(b"", data).decode("utf-8", "replace")


def _ensure_private_prompts_dir(queue_dir: Path) -> Path:
    """Create or verify ``<queue_dir>/agy-prompts`` as a real owner-only directory (never a symlink)."""
    prompts_dir = queue_dir / "agy-prompts"
    if prompts_dir.is_symlink():
        raise ValueError(f"refusing symlinked agy-prompts directory: {prompts_dir}")
    os.makedirs(prompts_dir, mode=0o700, exist_ok=True)
    status = prompts_dir.lstat()
    if not stat.S_ISDIR(status.st_mode):
        raise ValueError(f"agy-prompts path is not a directory: {prompts_dir}")
    if hasattr(os, "getuid") and status.st_uid != os.getuid():
        raise ValueError(f"agy-prompts directory is not owned by current user: {prompts_dir}")
    if status.st_mode & 0o077:
        os.chmod(prompts_dir, 0o700)
    return prompts_dir


def prune_prompt_files(queue_dir: Path, *, max_age: float = PROMPT_PRUNE_AGE_SECONDS,
                       now: Optional[float] = None) -> None:
    """Remove stale prompt files left behind by interrupted or un-ACKed deliveries."""
    prompts_dir = queue_dir / "agy-prompts"
    if prompts_dir.is_symlink() or not prompts_dir.is_dir():
        return
    cutoff = (time.time() if now is None else now) - max_age
    try:
        for entry in prompts_dir.glob("*.txt"):
            if entry.is_symlink():
                continue
            try:
                if entry.stat().st_mtime < cutoff:
                    entry.unlink(missing_ok=True)
            except OSError:
                continue
    except OSError:
        pass


def delivery_prompt(prompt: str, queue_dir: Path, request_id: str) -> tuple[str, Path]:
    """Write ``prompt`` to a private ``0o600`` file and return ``(short_pointer, prompt_file)``.

    Keeping full callback/message text out of argv prevents exposure via ``ps``
    and avoids OS ``ARG_MAX`` limits as well as prompt-echo false positives.
    """
    prompts_dir = _ensure_private_prompts_dir(queue_dir)
    prune_prompt_files(queue_dir)
    safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", request_id).lstrip(".") or "delivery"
    prompt_file = prompts_dir / f"{safe_id}.txt"
    if prompt_file.is_symlink():
        raise ValueError(f"refusing symlinked prompt file: {prompt_file}")
    private_files.write_private_text(prompt_file, prompt)
    pointer = (
        f"Read the Harness Reins delivery saved at {prompt_file} "
        "(it is inside the workspace directory added for this delivery), handle it, and run its ACK command."
    )
    return pointer, prompt_file


def delivery_command(
    session: str,
    prompt_arg: str,
    *,
    environment: Mapping[str, str],
    add_dirs: Sequence[str] = (),
    reins_commands: Sequence[str] = (),
) -> list[str]:
    """Build ``agy --server --resume <id> ... --prompt-interactive=<prompt>`` preserving the session's model."""
    found = agy_session.discover_executable(environment)
    executable = found.path if found is not None else environment.get(agy_adapter.AGY_BIN_ENV, "agy")
    cmd = [executable, "--server", "--resume", session]
    for directory in add_dirs:
        if directory:
            cmd.extend(["--add-dir", directory])
    if reins_commands:
        settings = agy_session.resume_settings(list(reins_commands), environment)
        if settings is not None:
            cmd.extend(["--settings", settings])
    # Use `--flag=value` so prompts beginning with `-` are never parsed as flags.
    cmd.append(f"--prompt-interactive={prompt_arg}")
    return cmd


def _has_any(text: str, markers: Sequence[str]) -> bool:
    return any(marker in text for marker in markers)


def _last_new_marker_pos(overlap: str, chunk: str, markers: Sequence[str]) -> int:
    """Last end-position of any marker that completes inside ``chunk`` (never re-matching inside ``overlap``)."""
    if not chunk:
        return -1
    combined = overlap + chunk
    boundary = len(overlap)
    best = -1
    for marker in markers:
        pos = combined.rfind(marker)
        if pos >= 0 and pos + len(marker) > boundary:
            end_pos = pos + len(marker)
            if end_pos > best:
                best = end_pos
    return best


def _close_pty_client(process: subprocess.Popen[bytes], master_fd: int, *, hangup_first: bool) -> int:
    """Detach or stop the short-lived injector client without disturbing ``agy server``."""
    fd = master_fd
    if hangup_first and fd >= 0:
        try:
            os.close(fd)
        except OSError:
            pass
        fd = -1
        try:
            return int(process.wait(timeout=5.0))
        except subprocess.TimeoutExpired:
            pass
    if process.poll() is None:
        try:
            process.terminate()
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            process.wait()
    if fd >= 0:
        try:
            os.close(fd)
        except OSError:
            pass
    return int(process.returncode or 0)


def deliver(
    session: str,
    prompt: str,
    *,
    cwd: str,
    queue_dir: Path,
    request_id: str,
    environment: Mapping[str, str],
    add_dirs: Sequence[str],
    reins_commands: Sequence[str],
    timeout: Optional[float],
    handled: Callable[[], bool],
    canceled: Optional[Callable[[], bool]] = None,
    poll: float = 0.25,
    idle_grace: float = IDLE_WITHOUT_ACK_GRACE_SECONDS,
    submission_timeout: float = SUBMISSION_TIMEOUT_SECONDS,
    now: Callable[[], float] = time.monotonic,
    status_check: Optional[Callable[[], ServerStatus]] = None,
) -> dict[str, object]:
    """Deliver ``prompt`` into ``session`` via ``agy --server`` in a PTY and wait for ACK or idle end.

    Raises:
        ServerDeliveryBlocked: pre-submission failure (missing server, untrusted workspace, auth required, etc.).
        subprocess.TimeoutExpired: ``timeout`` elapsed before the turn was submitted. After submission a timeout
            returns ``PUBLISHED_RETURN_CODE`` instead, so the daemon never sends the same prompt twice.
    """
    if not supported_platform():
        raise ServerDeliveryBlocked("Antigravity shared server delivery is not supported on Windows yet")

    import fcntl
    import pty
    import termios

    def fail_pre_submit(message: str) -> None:
        raise ServerDeliveryBlocked(message)

    try:
        prompt_arg, prompt_file = delivery_prompt(prompt, queue_dir, request_id)
    except (OSError, ValueError) as exc:
        fail_pre_submit(f"could not stage Antigravity delivery prompt: {exc}")
        raise  # pragma: no cover

    cmd = delivery_command(session, prompt_arg, environment=environment, add_dirs=add_dirs,
                           reins_commands=reins_commands)
    env = launch_environment(environment)
    env.setdefault("TERM", "xterm-256color")

    try:
        master_fd, slave_fd = pty.openpty()
    except OSError as exc:
        prompt_file.unlink(missing_ok=True)
        fail_pre_submit(f"could not allocate PTY for `agy --server`: {exc}")
        raise  # pragma: no cover

    try:
        fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
    except OSError:
        pass
    try:
        process = subprocess.Popen(
            cmd,
            stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
            cwd=cwd, env=env, close_fds=True, start_new_session=True,
        )
    except OSError as exc:
        os.close(slave_fd)
        os.close(master_fd)
        prompt_file.unlink(missing_ok=True)
        fail_pre_submit(f"could not start `agy --server`: {exc}")
        raise  # pragma: no cover
    os.close(slave_fd)

    decoder = _AnsiStreamDecoder()
    started = now()
    clean_tail = ""
    submitted = False
    in_idle_screen = False
    idle_since: Optional[float] = None
    eof = False
    hangup_on_exit = False
    cleanup_prompt_file = False

    try:
        while True:
            chunk_text = ""
            overlap = ""
            if eof:
                time.sleep(max(0.05, poll))
            else:
                ready, _, _ = select.select([master_fd], [], [], max(0.05, poll))
                if ready:
                    try:
                        raw = os.read(master_fd, 65536)
                    except OSError as exc:
                        if exc.errno in (errno.EIO, errno.EBADF):
                            raw = b""
                        else:
                            raise
                    if not raw:
                        eof = True
                        chunk_text = decoder.flush()
                    else:
                        chunk_text = decoder.feed(raw)
                    if chunk_text:
                        overlap = clean_tail[-64:]
                        clean_tail = (clean_tail + chunk_text)[-65536:]

            if handled():
                is_canceled = canceled() if canceled is not None else False
                if not is_canceled and AFTER_ACK_GRACE_SECONDS > 0:
                    time.sleep(AFTER_ACK_GRACE_SECONDS)
                hangup_on_exit = True
                cleanup_prompt_file = True
                return {"returncode": 0, "delivery": "agy_server",
                        **({"skipped": "canceled"} if is_canceled else {})}

            active_pos = _last_new_marker_pos(overlap, chunk_text, ACTIVE_MARKERS)
            idle_pos = _last_new_marker_pos(overlap, chunk_text, (IDLE_MARKER,))
            approval_pos = _last_new_marker_pos(overlap, chunk_text, APPROVAL_MARKERS)

            if not submitted:
                if all(marker in clean_tail for marker in UNTRUSTED_MARKERS):
                    cleanup_prompt_file = True
                    fail_pre_submit(f"Antigravity has not trusted {cwd}; run `agy` there once and accept")
                if active_pos >= 0:
                    submitted = True
                    if idle_pos > active_pos and approval_pos < idle_pos:
                        in_idle_screen = True
                        idle_since = now()
                    else:
                        in_idle_screen = False
                        idle_since = None
                elif now() - started >= submission_timeout:
                    if _has_any(clean_tail, AUTH_REQUIRED_MARKERS) or "not signed in" in clean_tail.lower():
                        cleanup_prompt_file = True
                        fail_pre_submit("Antigravity CLI is not signed in; run `agy login`")
                    st = status_check() if status_check is not None else server_status(environment)
                    if st.running and st.active_turns > 0:
                        # The turn is queued or active on the shared server even if the spinner wasn't seen.
                        submitted = True
                        in_idle_screen = False
                        idle_since = None
                    else:
                        cleanup_prompt_file = True
                        fail_pre_submit("`agy --server` did not start a turn within the submission timeout")
            else:
                if approval_pos >= 0 and approval_pos >= idle_pos:
                    in_idle_screen = False
                    idle_since = None
                elif active_pos >= 0 and active_pos >= idle_pos:
                    in_idle_screen = False
                    idle_since = None
                elif idle_pos >= 0:
                    in_idle_screen = True
                    if idle_since is None:
                        idle_since = now()
                if in_idle_screen and idle_since is not None and now() - idle_since >= idle_grace:
                    # Submitted turn returned to idle without ACK: do not trigger automatic replay.
                    hangup_on_exit = True
                    return {"returncode": PUBLISHED_RETURN_CODE, "delivery": "agy_server", "ended_without_ack": True}

            if process.poll() is not None:
                if not eof:
                    try:
                        while select.select([master_fd], [], [], 0.05)[0]:
                            extra = os.read(master_fd, 65536)
                            if not extra:
                                break
                            clean_tail = (clean_tail + decoder.feed(extra))[-65536:]
                    except OSError:
                        pass
                    clean_tail = (clean_tail + decoder.flush())[-65536:]
                if handled():
                    cleanup_prompt_file = True
                    return {"returncode": 0, "delivery": "agy_server"}
                if not submitted:
                    cleanup_prompt_file = True
                    excerpt = " ".join(clean_tail.strip().split())[-200:]
                    fail_pre_submit(f"`agy --server` exited before submitting ({process.returncode}): {excerpt}")
                if process.returncode != 0:
                    print(f"reins: warning: `agy --server` client exited with {process.returncode} after submitting "
                          f"callback {request_id}; suppressing automatic replay to avoid duplicate delivery",
                          file=sys.stderr, flush=True)
                return {"returncode": PUBLISHED_RETURN_CODE, "delivery": "agy_server"}

            if timeout and now() - started >= timeout:
                hangup_on_exit = submitted
                if submitted:  # the turn is in agy's hands: waiting longer is not a reason to send it again
                    return {"returncode": PUBLISHED_RETURN_CODE, "delivery": "agy_server", "timed_out": True}
                raise subprocess.TimeoutExpired(cmd, timeout)
    except BaseException:
        hangup_on_exit = submitted
        raise
    finally:
        _close_pty_client(process, master_fd, hangup_first=hangup_on_exit)
        if cleanup_prompt_file:
            prompt_file.unlink(missing_ok=True)
