"""Antigravity CLI (agy) integration contracts: shared agy server delivery, lock guards, and default install."""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import yaml

from harness_reins import cli
from harness_reins.commands.tui import live
from harness_reins.core import sessions
from harness_reins.engine import delivery as delivery_engine
from harness_reins.engine import dispatch
from harness_reins.engine import messages as message_engine
from harness_reins.engine import resume_environment
from harness_reins.engine import routes
from harness_reins.harness import AGENTS, ChildOptions, get_agent
from harness_reins.harness.agy import server as agy_server
from harness_reins.harness.agy import session as agy_session
from harness_reins.harness.agy import sessions as agy_sessions
from harness_reins.harness.claude import session as live_session
from harness_reins.install import skills as skill_install
from test_tui_live import FakeZellij, LiveCase, bare

CONVERSATION = "2b226add-59f9-42ee-bf33-285b515db906"
OTHER = "55556666-7777-8888-9999-000011112222"
POSIX_ONLY = unittest.skipIf(os.name == "nt", "the presence lock is checked with flock")

SUMMARY_SCHEMA = (
    "CREATE TABLE conversation_summaries (conversation_id text PRIMARY KEY, title text NOT NULL DEFAULT '', "
    "workspace_uris text NOT NULL, last_modified_time datetime NOT NULL, nesting_depth integer NOT NULL "
    "DEFAULT 0, parent_conversation_id text NOT NULL DEFAULT '')"
)


@contextlib.contextmanager
def window_holding(conversation: str, app_data: Path):
    """What an open agy process does: hold an exclusive flock on the conversation's presence file."""
    import fcntl

    presence = app_data / "presence"
    presence.mkdir(parents=True, exist_ok=True)
    with open(presence / f"{conversation}.lock", "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def add_conversation(app_data: Path, conversation: str, cwd: Path, title: str = "", *, depth: int = 0,
                     modified: str = "2026-11-27 16:20:39.449807923+00:00") -> None:
    import sqlite3

    (app_data / "conversations").mkdir(parents=True, exist_ok=True)
    (app_data / "conversations" / f"{conversation}.db").write_bytes(b"")
    connection = sqlite3.connect(app_data / agy_sessions.SUMMARIES_FILE)
    connection.execute(SUMMARY_SCHEMA.replace("CREATE TABLE", "CREATE TABLE IF NOT EXISTS"))
    connection.execute("INSERT OR REPLACE INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)",
                       (conversation, title, json.dumps([cwd.as_uri()]), modified, depth, "" if not depth else "p"))
    connection.commit()
    connection.close()


class AgyAdapterTests(unittest.TestCase):
    def test_registered_and_detected_from_the_conversation_variable(self):
        self.assertIn("agy", AGENTS.names)
        for environment in ({"ANTIGRAVITY_CONVERSATION_ID": CONVERSATION}, {"ANTIGRAVITY_AGENT": "1"},
                            {"ANTIGRAVITY_CONVERSATION_ID": CONVERSATION, "CLAUDECODE": "1",
                             "CLAUDE_CODE_SESSION_ID": "claude-parent"}):
            with self.subTest(environment=environment):
                self.assertEqual(AGENTS.detect(environment), "agy")
        # A DSH shell started from agy is still DSH.
        self.assertEqual(AGENTS.detect({"ANTIGRAVITY_AGENT": "1", "DSH_SESSION_ID": "session-x"}), "dsh")

    def test_session_values_and_the_csrf_token_never_reach_a_child_or_a_stored_resume(self):
        environment = {"ANTIGRAVITY_CONVERSATION_ID": CONVERSATION, "ANTIGRAVITY_AGENT": "1",
                       "ANTIGRAVITY_CSRF_TOKEN": "secret", "ANTIGRAVITY_LS_ADDRESS": "localhost:1",
                       "ANTIGRAVITY_APP_DATA_DIR": "/home/u/.gemini/antigravity-cli", "PATH": "/bin"}
        kept = resume_environment.session_environment(environment)
        self.assertEqual(kept, {"ANTIGRAVITY_APP_DATA_DIR": "/home/u/.gemini/antigravity-cli", "PATH": "/bin"})

    def test_resume_command_targets_shared_server(self):
        request = {"agent": "agy", "target": {"kind": "session", "session": CONVERSATION},
                   "queue_dir": "/q", "link_dir": "/l"}
        command = get_agent("agy").resume_command(request, {"REINS_AGY_BIN": "/opt/agy"})
        self.assertEqual(command, ["/opt/agy", "--server", "--resume", CONVERSATION, "--add-dir", "/q", "--add-dir", "/l"])

    def test_resume_settings_keeps_users_rules_and_allows_reins_agent_commands(self):
        with tempfile.TemporaryDirectory() as data:
            Path(data, "settings.json").write_text(json.dumps({"model": "x", "permissions": {
                "allow": ["command(git status)"], "deny": ["command(rm)"]}}), encoding="utf-8")
            environment = {"ANTIGRAVITY_APP_DATA_DIR": data}
            settings = json.loads(agy_session.resume_settings(["/opt/reins", "reins"], environment))
        self.assertEqual(set(settings), {"permissions"})  # Nothing else of the user's is overridden.
        permissions = settings["permissions"]
        self.assertEqual(permissions["deny"], ["command(rm)"])
        self.assertEqual(permissions["allow"][0], "command(git status)")
        for rule in ("command(/opt/reins ack)", "command(reins reply)", "command(reins goal ack)"):
            self.assertIn(rule, permissions["allow"])
        # Nothing that starts work is allowed automatically.
        self.assertFalse([rule for rule in permissions["allow"] if " run)" in rule or " agent)" in rule])

    def test_not_offered_as_a_child_agent(self):
        from harness_reins.harness import CHILD_AGENT_NAMES, get_child_agent
        self.assertNotIn("agy", CHILD_AGENT_NAMES)
        with self.assertRaisesRegex(ValueError, "unsupported child agent"):
            get_child_agent("agy")

    def test_children_are_refused_with_a_clear_message(self):
        options = ChildOptions(cwd="/w", result_path=Path("/r"), sandbox_mode="workspace-write", permission_mode="auto")
        with self.assertRaisesRegex(ValueError, "not supported yet"):
            get_agent("agy").child_command(options, {})

    def test_acknowledgement_explains_shared_server_delivery(self):
        text = dispatch.build_acknowledgement_text("reins ack x-c1", "agy")
        self.assertIn("agy server", text)
        self.assertNotIn("reins wait", text)

    def test_launcher_discovery(self):
        found = agy_session.discover_executable({"REINS_AGY_BIN": "/custom/agy"}, which=lambda name: None)
        self.assertEqual((found.path, found.source), ("/custom/agy", "configured"))
        found = agy_session.discover_executable({}, which=lambda name: "/usr/bin/agy")
        self.assertEqual((found.path, found.source), ("/usr/bin/agy", "path"))
        with tempfile.TemporaryDirectory() as home:
            binary = Path(home) / ".local" / "bin" / "agy"
            binary.parent.mkdir(parents=True)
            binary.write_text("#!/bin/sh\n")
            binary.chmod(0o755)
            found = agy_session.discover_executable({"HOME": home}, which=lambda name: None)
            if os.name != "nt":
                self.assertEqual((found.path, found.source), (str(binary), "standalone"))


class AgyInstallTests(unittest.TestCase):
    def test_default_install_includes_agy_without_any_flag(self):
        with tempfile.TemporaryDirectory() as home:
            with mock.patch.dict(os.environ, {
                "HOME": home, "USERPROFILE": home,
                "CODEX_HOME": str(Path(home) / ".codex"),
                "CLAUDE_CONFIG_DIR": str(Path(home) / ".claude"),
            }, clear=True):
                code = skill_install.install_skill(
                    argparse.Namespace(path=None, target=None, force=False, keep_existing=False))
            self.assertEqual(code, 0)
            skill = Path(home) / ".gemini" / "config" / "skills" / "harness-reins" / "SKILL.md"
            text = skill.read_text(encoding="utf-8")
            self.assertIn("Antigravity", text)
            self.assertIn("agy server", text)
            self.assertNotIn("--with-agy", text)
            frontmatter = yaml.safe_load(text.split("---", 2)[1])
            self.assertEqual(frontmatter["name"], "harness-reins")
            self.assertLessEqual(len(frontmatter["description"]), 1024)
            self.assertTrue((skill.parent / "REFERENCE.md").is_file())
            self.assertTrue((Path(home) / ".codex" / "skills" / "harness-reins" / "SKILL.md").is_file())
            self.assertTrue((Path(home) / ".claude" / "skills" / "harness-reins" / "SKILL.md").is_file())

    def test_setup_cli_has_no_with_agy_flag(self):
        with mock.patch.object(sys, "argv", ["reins", "setup", "--with-agy"]), \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as exited:
                cli.main()
        self.assertEqual(exited.exception.code, 2)


@POSIX_ONLY
class AgyServerTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        self.app_data = Path(self.home.name) / "agy"
        self.root = Path(self.home.name) / "queue"
        for state in ("pending", "running", "failed", "done", "acks", "locks"):
            (self.root / state).mkdir(parents=True, exist_ok=True)
        patcher = mock.patch.dict(os.environ, {
            "HOME": self.home.name, "REINS_HOME": str(Path(self.home.name) / ".reins"),
            "ANTIGRAVITY_APP_DATA_DIR": str(self.app_data), "ANTIGRAVITY_CONVERSATION_ID": CONVERSATION,
        }, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _fake_agy(self, script: str) -> Path:
        exe = Path(self.home.name) / "fake-agy"
        exe.write_text(f"#!{sys.executable}\n{script}\n", encoding="utf-8")
        exe.chmod(0o755)
        return exe

    def test_presence_lock_and_ownership_are_conservative(self):
        status = agy_server.ServerStatus(True, 99999, "http://127.0.0.1:1", "1.6.1", 0)
        self.assertFalse(agy_session.window_open(CONVERSATION, os.environ))
        self.assertFalse(agy_session.window_open("../../etc/passwd", os.environ))
        # Closed conversation: never shells out and returns False for both.
        with mock.patch.object(agy_server, "server_status", side_effect=AssertionError("should not probe closed")):
            self.assertFalse(agy_server.conversation_hosted_by_server(CONVERSATION, os.environ))
            self.assertFalse(agy_server.standalone_window_open(CONVERSATION, os.environ))
        with window_holding(CONVERSATION, self.app_data):
            self.assertTrue(agy_session.window_open(CONVERSATION, os.environ))
            # Held solely by agy server PID -> hosted by server.
            self.assertTrue(agy_server.conversation_hosted_by_server(CONVERSATION, os.environ,
                                                                     status=status, holders={99999}))
            self.assertFalse(agy_server.standalone_window_open(CONVERSATION, os.environ,
                                                               status=status, holders={99999}))
            # Held by another PID -> standalone window.
            self.assertFalse(agy_server.conversation_hosted_by_server(CONVERSATION, os.environ,
                                                                      status=status, holders={12345}))
            self.assertTrue(agy_server.standalone_window_open(CONVERSATION, os.environ,
                                                              status=status, holders={12345}))
            # Held by both server and another process -> conservative standalone.
            self.assertFalse(agy_server.conversation_hosted_by_server(CONVERSATION, os.environ,
                                                                      status=status, holders={99999, 12345}))
            # Unknown holders (None) -> conservative standalone.
            with mock.patch.object(agy_server, "presence_holder_pids", return_value=None):
                self.assertFalse(agy_server.conversation_hosted_by_server(CONVERSATION, os.environ, status=status))
                self.assertTrue(agy_server.standalone_window_open(CONVERSATION, os.environ, status=status))
        self.assertFalse(agy_session.window_open(CONVERSATION, os.environ))

    def test_daemon_selects_server_hosted_and_waits_for_standalone_window(self):
        request = {"schema": "reins.callback/1", "id": "task-c1", "callback_mode": "cli", "agent": "agy",
                   "target": {"kind": "session", "session": CONVERSATION}, "prompt": "[reins] callback",
                   "prompt_format": "full", "requires": [], "task": "train", "cwd": self.home.name}
        path = self.root / "pending" / "task-c1.json"
        path.write_text(json.dumps(request), encoding="utf-8")
        # Standalone window open -> daemon defers (never races standalone window).
        with window_holding(CONVERSATION, self.app_data), \
                mock.patch.object(agy_server, "conversation_hosted_by_server", return_value=False):
            self.assertIsNone(delivery_engine.select_pending(self.root, 10**12))
            self.assertEqual(message_engine.arrival({"harness": "agy", "session": CONVERSATION, "route": {}}), "window")
        # Hosted by agy server -> daemon delivers immediately and arrival is `live`.
        with window_holding(CONVERSATION, self.app_data), \
                mock.patch.object(agy_server, "conversation_hosted_by_server", return_value=True):
            self.assertEqual(delivery_engine.select_pending(self.root, 10**12), path)
            self.assertEqual(message_engine.arrival({"harness": "agy", "session": CONVERSATION, "route": {}}), "live")
        # Closed -> daemon selects and arrival is `resume`.
        self.assertEqual(delivery_engine.select_pending(self.root, 10**12), path)
        self.assertEqual(message_engine.arrival({"harness": "agy", "session": CONVERSATION, "route": {}}), "resume")

    def test_reins_wait_is_refused_for_agy(self):
        errors = io.StringIO()
        args = argparse.Namespace(queue_dir=str(self.root), task=None, session=None, agent=None,
                                  timeout=5, poll_interval=0.05)
        with contextlib.redirect_stderr(errors):
            self.assertEqual(live_session.wait(args), 2)
        self.assertIn("Antigravity", errors.getvalue())

    def test_sender_is_warned_when_recipient_is_in_standalone_window_only(self):
        from harness_reins.commands import messages as message_commands
        from harness_reins.store import link
        link.save_session(self.root, {"schema": "reins.session/v1", "name": "lab", "harness": "agy",
                                      "session": CONVERSATION, "cwd": self.home.name})
        sent = [{"to": {"name": "lab"}}]
        def note() -> str:
            errors = io.StringIO()
            with contextlib.redirect_stderr(errors):
                message_commands._warn_unattended(self.root, sent)
            return errors.getvalue()
        self.assertEqual(note(), "")  # Closed: agy server delivers it.
        with window_holding(CONVERSATION, self.app_data), \
                mock.patch.object(agy_server, "conversation_hosted_by_server", return_value=True):
            self.assertEqual(note(), "")  # Hosted on agy server: arrives live.
        with window_holding(CONVERSATION, self.app_data), \
                mock.patch.object(agy_server, "conversation_hosted_by_server", return_value=False):
            text = note()
            self.assertIn("standalone Antigravity window", text)
            self.assertIn("agy --server", text)
            self.assertNotIn("reins wait", text)

    def test_parse_server_status_and_stderr_support_detection(self):
        running = agy_server.parse_server_status(
            "Status: running\nPID: 4242\nAddress: http://127.0.0.1:37641\nVersion: 1.6.1\nActive turns: 2\n"
        )
        self.assertEqual(running, agy_server.ServerStatus(True, 4242, "http://127.0.0.1:37641", "1.6.1", 2))
        self.assertEqual(agy_server.parse_server_status("Status: inactive\n"),
                         agy_server.ServerStatus(False, None, None, None, 0))

        exe = self._fake_agy("import sys; sys.exit(0)")
        env = dict(os.environ, REINS_AGY_BIN=str(exe))
        agy_server._SUPPORT_CACHE.clear()
        self.addCleanup(agy_server._SUPPORT_CACHE.clear)
        calls: list[list[str]] = []

        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            if argv[-2:] == ["server", "--help"]:
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="Subcommands:\n  start\n  status\n")
            if argv[-2:] == ["server", "status"]:
                started = any(c[-2:] == ["server", "start"] and c[0] == str(exe) for c in calls)
                out = "Status: running\nPID: 7777\nVersion: 1.6.1\n" if started else "Status: inactive\n"
                return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")
            if argv[0].endswith("systemd-run"):
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="no user bus")
            return subprocess.CompletedProcess(argv, 0, stdout="started\n", stderr="")

        with mock.patch.object(agy_server, "scoped", side_effect=lambda argv, _e: ["/usr/bin/systemd-run", "--", *argv]):
            st = agy_server.ensure_server(env, run=fake_run, sleep=lambda _s: None)
        self.assertEqual(st, agy_server.ServerStatus(True, 7777, None, "1.6.1", 0))
        self.assertTrue(any(c[0].endswith("systemd-run") for c in calls))
        self.assertTrue(any(c == [str(exe), "server", "start"] for c in calls))

    def test_delivery_prompt_always_stages_private_file_and_refuses_symlinks(self):
        arg, prompt_file = agy_server.delivery_prompt("- leading dash secret payload", self.root, "..cb-1")
        self.assertTrue(prompt_file.is_file())
        self.assertFalse(prompt_file.name.startswith("."))
        self.assertIn(str(prompt_file), arg)
        self.assertNotIn("secret payload", arg)
        self.assertEqual(prompt_file.read_text(encoding="utf-8"), "- leading dash secret payload")
        self.assertEqual(prompt_file.stat().st_mode & 0o077, 0)
        self.assertEqual(prompt_file.parent.stat().st_mode & 0o077, 0)
        cmd = agy_server.delivery_command(CONVERSATION, arg,
                                          environment={"REINS_AGY_BIN": "/opt/agy", "ANTIGRAVITY_APP_DATA_DIR": str(self.app_data)},
                                          add_dirs=[str(self.root)], reins_commands=["reins"])
        self.assertEqual(cmd[:4], ["/opt/agy", "--server", "--resume", CONVERSATION])
        self.assertIn(f"--prompt-interactive={arg}", cmd)
        self.assertNotIn("--model", cmd)

        old = prompt_file.parent / "stale.txt"
        old.write_text("old", encoding="utf-8")
        os.utime(old, (1000, 1000))
        agy_server.prune_prompt_files(self.root, max_age=60.0, now=10000.0)
        self.assertFalse(old.exists())
        self.assertTrue(prompt_file.exists())

        other_root = Path(self.home.name) / "symq"
        other_root.mkdir()
        target_dir = Path(self.home.name) / "real-prompts"
        target_dir.mkdir()
        (other_root / "agy-prompts").symlink_to(target_dir)
        with self.assertRaisesRegex(ValueError, "symlinked"):
            agy_server.delivery_prompt("hello", other_root, "cb-sym")

    def test_launch_environment_strips_worker_internal_and_secret_vars(self):
        clean = agy_server.launch_environment({
            "ANTIGRAVITY_CSRF_TOKEN": "secret",
            "ANTIGRAVITY_CONVERSATION_ID": CONVERSATION,
            "REINS_RESUMED_TARGET": f"session:{CONVERSATION}",
            "CODEX_LONG_TASK_DELIVERY_LOCK_FD": "5",
            "CODEX_LONG_TASK_DELIVERY_LOCK_FDS": "[5, 6]",
            "ANTIGRAVITY_APP_DATA_DIR": str(self.app_data),
            "PATH": "/usr/bin",
        })
        for dropped in ("ANTIGRAVITY_CSRF_TOKEN", "ANTIGRAVITY_CONVERSATION_ID",
                        "REINS_RESUMED_TARGET", "CODEX_LONG_TASK_DELIVERY_LOCK_FD",
                        "CODEX_LONG_TASK_DELIVERY_LOCK_FDS"):
            self.assertNotIn(dropped, clean)
        self.assertEqual(clean["ANTIGRAVITY_APP_DATA_DIR"], str(self.app_data))

    def test_corrupt_settings_json_fails_closed_preserving_user_permissions(self):
        with tempfile.TemporaryDirectory() as data:
            Path(data, "settings.json").write_text("{not valid json", encoding="utf-8")
            with contextlib.redirect_stderr(io.StringIO()) as errors:
                settings = agy_session.resume_settings(["reins"], {"ANTIGRAVITY_APP_DATA_DIR": data})
        self.assertIsNone(settings)
        self.assertIn("omitting --settings", errors.getvalue())

    def test_ansi_stream_decoder_handles_split_csi_and_osc_st(self):
        dec = agy_server._AnsiStreamDecoder()
        out = (dec.feed(b"hello \x1b[38;2;") + dec.feed(b"255;0mworld\x1b]0;title\x1b")
               + dec.feed(b"\\!") + dec.flush())
        self.assertEqual(out, "hello world!")

    def test_deliver_writes_ack_and_detaches_cleanly(self):
        ack_file = self.root / "acks" / "cb-ok.json"
        exe = self._fake_agy(f"""
import time
from pathlib import Path
print("? for shortcuts", flush=True)
time.sleep(0.05)
print("esc to cancel\\nWorking...", flush=True)
time.sleep(0.1)
Path({str(ack_file)!r}).write_text('{{"id":"cb-ok"}}')
time.sleep(10)
""")
        env = dict(os.environ, REINS_AGY_BIN=str(exe))
        with mock.patch.object(agy_server, "AFTER_ACK_GRACE_SECONDS", 0.0):
            result = agy_server.deliver(
                CONVERSATION, "[reins] ok", cwd=self.home.name, queue_dir=self.root, request_id="cb-ok",
                environment=env, add_dirs=[str(self.root)], reins_commands=["reins"], timeout=10.0,
                handled=ack_file.exists, poll=0.05,
            )
        self.assertEqual(result, {"returncode": 0, "delivery": "agy_server"})

    def test_deliver_blocks_untrusted_workspace_without_confirming(self):
        exe = self._fake_agy("""
import time
print("Do you trust the contents of this project?\\n> Yes, I trust this folder", flush=True)
time.sleep(10)
""")
        env = dict(os.environ, REINS_AGY_BIN=str(exe))
        with self.assertRaises(agy_server.ServerDeliveryBlocked):
            agy_server.deliver(
                CONVERSATION, "[reins] x", cwd=self.home.name, queue_dir=self.root, request_id="cb-u",
                environment=env, add_dirs=[], reins_commands=["reins"], timeout=10.0,
                handled=lambda: False, poll=0.05,
            )

    def test_deliver_idle_without_ack_busy_eof_nonzero_exit_and_interrupt(self):
        # 1. Idle without ACK returns PUBLISHED_RETURN_CODE and ignores bare "Approve" + pre-active idle.
        exe = self._fake_agy("""
import time
print("? for shortcuts", flush=True)
time.sleep(0.05)
print("esc to cancel\\nWorking...", flush=True)
time.sleep(0.4)
print("Approve this PR summary\\n? for shortcuts", flush=True)
time.sleep(10)
""")
        t0 = __import__("time").monotonic()
        res = agy_server.deliver(
            CONVERSATION, "[reins] no-ack", cwd=self.home.name, queue_dir=self.root, request_id="cb-idle",
            environment=dict(os.environ, REINS_AGY_BIN=str(exe)), add_dirs=[], reins_commands=["reins"],
            timeout=10.0, handled=lambda: False, poll=0.05, idle_grace=0.2,
        )
        self.assertEqual(res, {"returncode": agy_server.PUBLISHED_RETURN_CODE, "delivery": "agy_server",
                               "ended_without_ack": True})
        self.assertGreaterEqual(__import__("time").monotonic() - t0, 0.55)

        # 2. Active turn on server past submission_timeout keeps waiting until ACK.
        ack_file = self.root / "acks" / "cb-busy.json"
        exe_busy = self._fake_agy(f"""
import time
from pathlib import Path
print("? for shortcuts", flush=True)
time.sleep(0.35)
Path({str(ack_file)!r}).write_text('{{"id":"cb-busy"}}')
time.sleep(5)
""")
        busy_status = agy_server.ServerStatus(True, 1111, None, "1.6.1", 1)
        with mock.patch.object(agy_server, "AFTER_ACK_GRACE_SECONDS", 0.0):
            res_busy = agy_server.deliver(
                CONVERSATION, "[reins] busy", cwd=self.home.name, queue_dir=self.root, request_id="cb-busy",
                environment=dict(os.environ, REINS_AGY_BIN=str(exe_busy)), add_dirs=[], reins_commands=["reins"],
                timeout=10.0, handled=ack_file.exists, poll=0.05, submission_timeout=0.15,
                status_check=lambda: busy_status,
            )
        self.assertEqual(res_busy, {"returncode": 0, "delivery": "agy_server"})

        # 3. Nonzero exit after submission still returns PUBLISHED_RETURN_CODE (no replay).
        exe_eof = self._fake_agy("""
import os, sys, time
print("esc to cancel\\nWorking...", flush=True)
os.close(1)
os.close(2)
time.sleep(0.15)
sys.exit(1)
""")
        with contextlib.redirect_stderr(io.StringIO()):
            res_eof = agy_server.deliver(
                CONVERSATION, "[reins] eof", cwd=self.home.name, queue_dir=self.root, request_id="cb-eof",
                environment=dict(os.environ, REINS_AGY_BIN=str(exe_eof)), add_dirs=[], reins_commands=["reins"],
                timeout=5.0, handled=lambda: False, poll=0.05,
            )
        self.assertEqual(res_eof, {"returncode": agy_server.PUBLISHED_RETURN_CODE, "delivery": "agy_server"})

        # 4. Interrupt after submission detaches with hangup_first=True (SIGHUP, not SIGTERM).
        exe_int = self._fake_agy("import time; print('esc to cancel\\nWorking...', flush=True); time.sleep(10)")
        calls = iter([False, False, True])
        def interrupting_handled() -> bool:
            if next(calls, True):
                raise KeyboardInterrupt()
            return False
        hangup_flags: list[bool] = []
        real_close = agy_server._close_pty_client
        def spy_close(proc, fd, *, hangup_first: bool):
            hangup_flags.append(hangup_first)
            return real_close(proc, fd, hangup_first=hangup_first)
        with mock.patch.object(agy_server, "_close_pty_client", side_effect=spy_close):
            with self.assertRaises(KeyboardInterrupt):
                agy_server.deliver(
                    CONVERSATION, "[reins] int", cwd=self.home.name, queue_dir=self.root, request_id="cb-int",
                    environment=dict(os.environ, REINS_AGY_BIN=str(exe_int)), add_dirs=[], reins_commands=["reins"],
                    timeout=5.0, handled=interrupting_handled, poll=0.05,
                )
        self.assertEqual(hangup_flags, [True])

    def test_a_timeout_after_the_turn_started_is_never_a_reason_to_send_it_again(self):
        exe = self._fake_agy("import time; print('esc to cancel\\nWorking...', flush=True); time.sleep(10)")
        res = agy_server.deliver(
            CONVERSATION, "[reins] long turn", cwd=self.home.name, queue_dir=self.root, request_id="cb-long",
            environment=dict(os.environ, REINS_AGY_BIN=str(exe)), add_dirs=[], reins_commands=["reins"],
            timeout=0.6, handled=lambda: False, poll=0.05,
        )
        self.assertEqual(res["returncode"], agy_server.PUBLISHED_RETURN_CODE)  # awaiting ACK, not a failed attempt
        # Before the turn started, a timeout is still a timeout.
        silent = self._fake_agy("import time; time.sleep(10)")
        with self.assertRaises(subprocess.TimeoutExpired):
            agy_server.deliver(
                CONVERSATION, "[reins] silent", cwd=self.home.name, queue_dir=self.root, request_id="cb-silent",
                environment=dict(os.environ, REINS_AGY_BIN=str(silent)), add_dirs=[], reins_commands=["reins"],
                timeout=0.4, handled=lambda: False, poll=0.05, submission_timeout=5.0,
            )

    def test_a_server_that_keeps_starting_past_the_timeout_is_still_found(self):
        exe = self._fake_agy("import sys; sys.exit(0)")
        calls = []
        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            if argv[-2:] == ["server", "start"]:
                raise subprocess.TimeoutExpired(argv, 30)
            started = any(c[-2:] == ["server", "start"] for c in calls)
            out = "running pid 4242 version 1.6.1 active turns 0" if started else "not running"
            return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")
        with mock.patch.object(agy_server, "supports_server", return_value=True), \
                mock.patch.object(agy_server, "parse_server_status",
                                  side_effect=lambda out: agy_server.ServerStatus(True, 4242, None, "1.6.1", 0)
                                  if "pid" in out else agy_server.ServerStatus(False, None, None, None, 0)):
            st = agy_server.ensure_server(dict(os.environ, REINS_AGY_BIN=str(exe)), run=fake_run,
                                          sleep=lambda _s: None)
        self.assertIsNotNone(st)

    def test_delivery_worker_never_falls_back_to_headless_and_guards_toctou(self):
        add_conversation(self.app_data, CONVERSATION, Path(self.home.name), "demo")

        def run_worker_with(patches):
            payload = {
                "command": ["agy", "--server", "--resume", CONVERSATION],
                "prompt": "[reins] x-c1", "cwd": self.home.name, "queue_dir": str(self.root), "timeout": 5.0,
                "ack_path": str(self.root / "acks" / "x-c1.json"),
                "canceled_path": str(self.root / "canceled" / "x-c1.json"),
                "environment": {"ANTIGRAVITY_APP_DATA_DIR": str(self.app_data), "HOME": self.home.name},
                "request": {"id": "x-c1", "agent": "agy", "callback_mode": "cli",
                            "target": {"kind": "session", "session": CONVERSATION}, "queue_dir": str(self.root)},
            }
            output = io.StringIO()
            read_fd, lock_fd = os.pipe()
            self.addCleanup(os.close, read_fd)
            with contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.dict(os.environ, {"CODEX_LONG_TASK_DELIVERY_LOCK_FDS": json.dumps([lock_fd])}))
                stack.enter_context(mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))))
                stack.enter_context(mock.patch.object(sys, "stdout", output))
                stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
                popen = stack.enter_context(mock.patch.object(delivery_engine.subprocess, "Popen"))
                for p in patches:
                    stack.enter_context(p)
                delivery_engine.delivery_worker_main()
            return json.loads(output.getvalue()), popen.called

        # 1. Server unavailable -> blocked (126), NEVER falls back to subprocess.Popen (`agy -p`).
        res_unavail, popen_unavail = run_worker_with([
            mock.patch.object(agy_server, "ensure_server", return_value=None),
        ])
        self.assertEqual((res_unavail["returncode"], res_unavail["delivery_state"]), (126, "blocked"))
        self.assertFalse(popen_unavail)

        # 2. ServerDeliveryBlocked -> blocked (126), NEVER falls back to subprocess.Popen.
        res_blk, popen_blk = run_worker_with([
            mock.patch.object(agy_server, "ensure_server",
                              return_value=agy_server.ServerStatus(True, 99999, None, "1.6.1", 0)),
            mock.patch.object(agy_server, "deliver", side_effect=agy_server.ServerDeliveryBlocked("untrusted")),
        ])
        self.assertEqual((res_blk["returncode"], res_blk["delivery_state"]), (126, "blocked"))
        self.assertFalse(popen_blk)

        # 3. TOCTOU: standalone window opens during ensure_server -> returns 123, NEVER calls deliver().
        deliver_spy = mock.Mock()
        seen_envs: list[dict[str, str]] = []
        holder = contextlib.ExitStack()
        self.addCleanup(holder.close)
        def ensure_and_open_standalone(env):
            seen_envs.append(dict(env))
            holder.enter_context(window_holding(CONVERSATION, self.app_data))
            return agy_server.ServerStatus(True, 99999, None, "1.6.1", 0)
        res_race, popen_race = run_worker_with([
            mock.patch.object(agy_server, "ensure_server", side_effect=ensure_and_open_standalone),
            mock.patch.object(agy_server, "conversation_hosted_by_server", return_value=False),
            mock.patch.object(agy_server, "deliver", deliver_spy),
        ])
        self.assertEqual((res_race["returncode"], res_race["delivery_state"]), (123, "waiting_for_window"))
        deliver_spy.assert_not_called()
        self.assertFalse(popen_race)
        self.assertTrue(seen_envs and "REINS_RESUMED_TARGET" not in seen_envs[0])

    def test_process_selected_suppresses_replay_on_published_and_preserves_blocked_error(self):
        req_id = "agy-pub-c1"
        req = {"schema": "reins.callback/1", "id": req_id, "callback_mode": "cli", "agent": "agy",
               "target": {"kind": "session", "session": CONVERSATION}, "prompt": "[reins] pub",
               "prompt_format": "full", "requires": [], "task": "train", "cwd": self.home.name}
        pending = self.root / "pending" / f"{req_id}.json"
        pending.write_text(json.dumps(req), encoding="utf-8")
        args = argparse.Namespace(retries=3, retry_delay=1.0, retry_backoff=2.0, resume_timeout=0.0, resume_stall=0.0)
        with mock.patch.object(delivery_engine, "run_resume_until_exit_or_ack",
                               return_value=(subprocess.CompletedProcess(["agy"], agy_server.PUBLISHED_RETURN_CODE), False, False)):
            delivery_engine.process_selected(self.root, args, pending)
        saved = json.loads(pending.read_text(encoding="utf-8"))
        self.assertEqual(saved["delivery_state"], "queued_awaiting_ack")
        self.assertEqual(saved["attempts"], 0)
        self.assertIsNone(delivery_engine.select_pending(self.root, 10**12))

        req_id2 = "agy-blk-c1"
        req2 = dict(req, id=req_id2)
        pending2 = self.root / "pending" / f"{req_id2}.json"
        pending2.write_text(json.dumps(req2), encoding="utf-8")
        with mock.patch.object(delivery_engine, "run_resume_until_exit_or_ack",
                               return_value=(subprocess.CompletedProcess(["agy"], 126, stderr="Antigravity has not trusted /w"), False, False)), \
                contextlib.redirect_stderr(io.StringIO()):
            delivery_engine.process_selected(self.root, args, pending2)
        failed = json.loads((self.root / "failed" / f"{req_id2}.json").read_text(encoding="utf-8"))
        self.assertIn("Antigravity has not trusted /w", failed["last_error"])

    def test_server_status_and_presence_holders_handle_errors_and_macos_lsof(self):
        self.assertFalse(agy_server.server_status(
            {"REINS_AGY_BIN": "/opt/agy"},
            run=lambda *a, **kw: (_ for _ in ()).throw(subprocess.TimeoutExpired("agy", 5)),
        ).running)
        self.assertFalse(agy_server.server_status(
            {"REINS_AGY_BIN": "/opt/agy"},
            run=lambda *a, **kw: subprocess.CompletedProcess(a[0], 1, stdout="Status: running", stderr="err"),
        ).running)
        with window_holding(CONVERSATION, self.app_data), \
                mock.patch.object(sys, "platform", "darwin"), \
                mock.patch.object(os.path, "isfile", return_value=True):
            self.assertEqual(
                agy_server.presence_holder_pids(
                    CONVERSATION, os.environ, proc=Path("/nonexistent-proc"),
                    run=lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, stdout="4242\n", stderr=""),
                ),
                {4242},
            )
            self.assertIsNone(
                agy_server.presence_holder_pids(
                    CONVERSATION, os.environ, proc=Path("/nonexistent-proc"),
                    run=lambda *a, **kw: subprocess.CompletedProcess(a[0], 1, stdout="", stderr="lsof: warning"),
                )
            )

    def test_routes_inspect_reports_shared_server_and_blocks_without_server(self):
        req = {"agent": "agy", "callback_mode": "cli", "target": {"kind": "session", "session": CONVERSATION}}
        with mock.patch.object(agy_server, "conversation_hosted_by_server", return_value=True):
            report = routes.inspect_route(req)
        self.assertEqual((report["status"], report["transport"]), ("owner_reachable", "agy_server"))
        with mock.patch.object(agy_server, "conversation_hosted_by_server", return_value=False), \
                mock.patch.object(agy_server, "standalone_window_open", return_value=False), \
                mock.patch.object(agy_server, "supports_server", return_value=False):
            report_blocked = routes.inspect_route(req)
        self.assertEqual((report_blocked["status"], report_blocked["reason"]), ("blocked", "agy_server_unavailable"))


class AgyDeliveryGuardTests(unittest.TestCase):
    def test_a_conversation_agy_does_not_have_is_never_resumed(self):
        with tempfile.TemporaryDirectory() as tmp:
            payload = {"command": ["agy", "--server", "--resume", CONVERSATION], "prompt": "[reins] x-c1", "cwd": tmp,
                       "queue_dir": tmp, "timeout": 5.0, "ack_path": str(Path(tmp) / "ack.json"),
                       "canceled_path": str(Path(tmp) / "canceled.json"),
                       "environment": {"ANTIGRAVITY_APP_DATA_DIR": str(Path(tmp) / "agy"), "HOME": tmp},
                       "request": {"id": "x-c1", "agent": "agy", "callback_mode": "cli",
                                   "target": {"kind": "session", "session": CONVERSATION}}}
            output = io.StringIO()
            read_fd, lock_fd = os.pipe()
            self.addCleanup(os.close, read_fd)
            with mock.patch.dict(os.environ, {"REINS_HOME": str(Path(tmp) / ".reins"),
                                              "CODEX_LONG_TASK_DELIVERY_LOCK_FDS": json.dumps([lock_fd])}), \
                    mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
                    mock.patch.object(sys, "stdout", output), contextlib.redirect_stderr(io.StringIO()), \
                    mock.patch.object(delivery_engine.subprocess, "Popen") as popen:
                delivery_engine.delivery_worker_main()
            popen.assert_not_called()
            result = json.loads(output.getvalue())
            self.assertEqual((result["returncode"], result["delivery_state"]), (126, "blocked"))


class CredentialTests(unittest.TestCase):
    """Antigravity's CSRF token never reaches a task, its stored environment or a resumed process."""

    def test_secrets_are_dropped_and_the_rest_kept(self):
        kept = AGENTS.without_secrets({"ANTIGRAVITY_CSRF_TOKEN": "s", "ANTIGRAVITY_SIDECAR_UI_TOKEN": "s",
                                       "ANTIGRAVITY_CONVERSATION_ID": "c", "PATH": "/bin"})
        self.assertEqual(kept, {"ANTIGRAVITY_CONVERSATION_ID": "c", "PATH": "/bin"})

    def test_a_submitted_task_does_not_store_the_token(self):
        from harness_reins.commands import work as work_commands
        from harness_reins.engine import tasks as managed_tasks
        from harness_reins.owners.linux import SystemdUserBackend
        from harness_reins.store import layout
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "queue"
            args = argparse.Namespace(
                backend="systemd", agent="agy", cwd=temporary, task="job", command=None, exit_code=None, message=None,
                session="5b1f0c2e-8d7a-4c3b-9e6f-1a2b3c4d5e6f", last=False, via_daemon=False, queue_dir=str(root),
                approvals_reviewer="auto_review", approval_policy="on-request", sandbox_mode="workspace-write",
                dry_run=False, strict=False, wrapped_command=[sys.executable, "-c", "pass"])
            with mock.patch.object(sys, "platform", "linux"), \
                    mock.patch.object(SystemdUserBackend, "available", return_value=True), \
                    mock.patch.object(SystemdUserBackend, "launch"), \
                    mock.patch.object(managed_tasks, "screen_binary", return_value=None), \
                    mock.patch.object(agy_server, "supports_server", return_value=True), \
                    mock.patch.dict(os.environ, {"ANTIGRAVITY_CSRF_TOKEN": "token-must-not-leak", "KEEP_ME": "1"}), \
                    contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
                work_commands.run(args)
            stored = next(layout.managed_tasks_root(root).glob("*/environment.json")).read_text(encoding="utf-8")
            self.assertNotIn("token-must-not-leak", stored)
            self.assertIn("KEEP_ME", stored)


class HeadlessRuleTests(unittest.TestCase):
    def test_no_rule_reaches_another_inbox_or_clears_alerts(self):
        with tempfile.TemporaryDirectory() as temporary:
            settings = json.loads(agy_session.resume_settings(["reins"], {"ANTIGRAVITY_APP_DATA_DIR": temporary}))
        allow = settings["permissions"]["allow"]
        self.assertIn("command(reins reply)", allow)
        self.assertIn("command(reins message show)", allow)
        self.assertFalse(any("inbox" in rule or rule == "command(reins message)" for rule in allow))
        self.assertFalse(any(rule.startswith(f"command(reins {word}") for rule in allow for word in ("run", "agent", "done")))


@POSIX_ONLY
class AgyPanelTests(LiveCase):
    def setUp(self) -> None:
        super().setUp()
        self.app_data = self.home / "agy"
        self.workdir = self.home / "w"
        self.workdir.mkdir()
        self.agy = self.home / "bin" / "agy"
        self.agy.parent.mkdir()
        self.agy.write_text("#!/bin/sh\n")
        self.agy.chmod(0o755)
        patcher = mock.patch.dict(os.environ, {"REINS_HOME": str(self.home / ".reins")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.ran: list = []
        self.server_ready = agy_server.ServerStatus(True, 99999, "http://127.0.0.1:1", "1.6.1", 0)

        def run(argv, **kwargs):
            self.ran.append(list(argv))
            words = list(argv)
            if "register" in words:
                from harness_reins.store import link
                option = lambda flag: words[words.index(flag) + 1] if flag in words else None
                link.save_session(self.root, {"schema": "reins.session/v1", "name": words[words.index("register") + 1],
                                              "harness": option("--agent"), "session": option("--session"),
                                              "cwd": option("--cwd"), "route": {}})
            return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

        self.backend = live.LiveBackend(
            queue_root=self.root, zellij=self.zellij, now=lambda: self.now, codex_writers=dict, run=run,
            environment={"PATH": "/nowhere", "HOME": str(self.home), "REINS_AGY_BIN": str(self.agy),
                         "ANTIGRAVITY_APP_DATA_DIR": str(self.app_data)})
        self.backend.sleep = lambda seconds: setattr(self, "now", self.now + seconds)

    def rows(self):
        return {row.session: row for row in self.backend.sessions()}

    def test_top_level_conversations_are_listed_with_title_and_directory(self) -> None:
        add_conversation(self.app_data, CONVERSATION, self.workdir, "Fix the parser")
        add_conversation(self.app_data, OTHER, self.workdir, "a subagent", depth=1)
        rows = self.rows()
        self.assertNotIn(OTHER, rows)
        row = rows[CONVERSATION]
        self.assertEqual((row.agent, row.state, row.title, row.cwd), ("agy", sessions.CLOSED, "Fix the parser",
                                                                      str(self.workdir)))
        self.assertIn("agy", self.backend.new_agents())

    def test_open_and_new_always_use_shared_server_and_fail_cleanly_without_it(self) -> None:
        add_conversation(self.app_data, CONVERSATION, self.workdir, "Fix the parser")
        self.rows()
        # Without agy server support -> refused cleanly (NO standalone fallback!).
        with mock.patch.object(agy_server, "supports_server", return_value=False):
            refused = self.backend.open_session(CONVERSATION)
        self.assertFalse(refused.ok)
        self.assertIn("agy server", refused.message)
        self.assertEqual(self.zellij.opened, [])

        # With agy server ready -> opens with `--server --resume` and Enter focuses the pane.
        with mock.patch.object(agy_server, "supports_server", return_value=True), \
                mock.patch.object(agy_server, "ensure_server", return_value=self.server_ready):
            result = self.backend.open_session(CONVERSATION)
            self.assertTrue(result.ok, result.message)
            [(argv, name, _where, _close)] = self.zellij.opened
            self.assertEqual(bare(argv), [str(self.agy), "--server", "--resume", CONVERSATION])
            self.assertEqual(name, "agy 2b226add Fix the parser")
            self.zellij.pane_list = [{"id": 9, "is_plugin": False, "title": name}]
            with window_holding(CONVERSATION, self.app_data), \
                    mock.patch.object(agy_server, "conversation_hosted_by_server", return_value=True):
                self.assertEqual(self.rows()[CONVERSATION].state, sessions.ATTACHED)
                self.backend.open_session(CONVERSATION)
        self.assertEqual(self.zellij.focused, ["terminal_9"])
        self.assertEqual(len(self.zellij.opened), 1)

    def test_server_hosted_session_stays_openable_and_stop_never_calls_claude_stop(self) -> None:
        add_conversation(self.app_data, CONVERSATION, self.workdir, "Shared conv")
        with window_holding(CONVERSATION, self.app_data), \
                mock.patch.object(agy_server, "conversation_hosted_by_server", return_value=True), \
                mock.patch.object(agy_server, "supports_server", return_value=True), \
                mock.patch.object(agy_server, "ensure_server", return_value=self.server_ready):
            request = {"agent": "agy", "target": {"kind": "session", "session": CONVERSATION}}
            lock = delivery_engine.acquire_target_lock(request, blocking=False)
            self.addCleanup(__import__("harness_reins.store.records", fromlist=["x"]).release_owner_lock, lock,
                            remove=False)
            self.assertEqual(self.rows()[CONVERSATION].state, sessions.RUNNING)
            result = self.backend.open_session(CONVERSATION)
            self.assertTrue(result.ok, result.message)
            with mock.patch.object(live.claude_background, "stop") as claude_stop:
                stopped = self.backend.stop_session(CONVERSATION)
            self.assertFalse(stopped.ok)
            self.assertIn("shared agy server", stopped.message)
            claude_stop.assert_not_called()

    def test_standalone_foreign_window_is_never_opened_beside(self) -> None:
        add_conversation(self.app_data, CONVERSATION, self.workdir, "Fix the parser")
        with window_holding(CONVERSATION, self.app_data), \
                mock.patch.object(agy_server, "conversation_hosted_by_server", return_value=False):
            self.assertEqual(self.rows()[CONVERSATION].state, sessions.FOREIGN)
            self.assertFalse(self.backend.open_session(CONVERSATION).ok)
        self.assertEqual(self.zellij.opened, [])

    def test_a_conversation_agy_no_longer_has_is_not_opened(self) -> None:
        add_conversation(self.app_data, CONVERSATION, self.workdir, "Fix the parser")
        self.rows()
        (self.app_data / "conversations" / f"{CONVERSATION}.db").unlink()
        with mock.patch.object(agy_server, "supports_server", return_value=True), \
                mock.patch.object(agy_server, "ensure_server", return_value=self.server_ready):
            self.assertFalse(self.backend.open_session(CONVERSATION).ok)
        self.assertEqual(self.zellij.opened, [])

    def new_pane_creates(self, conversation: str):
        opened = self.zellij.new_pane
        holding = contextlib.ExitStack()
        self.addCleanup(holding.close)

        def new_pane(argv, **kwargs):
            add_conversation(self.app_data, conversation, self.workdir, modified="0001-01-01 00:00:00+00:00")
            holding.enter_context(window_holding(conversation, self.app_data))
            return opened(argv, **kwargs)
        self.zellij.new_pane = new_pane

    def test_a_new_window_uses_server_names_and_registers_on_first_prompt(self) -> None:
        add_conversation(self.app_data, OTHER, self.workdir, "older")
        with mock.patch.object(agy_server, "supports_server", return_value=True), \
                mock.patch.object(agy_server, "ensure_server", return_value=self.server_ready):
            result = self.backend.new_session("agy", str(self.workdir), "lab-agy")
            # Duplicate pending name is refused before starting a second pane.
            dup = self.backend.new_session("agy", str(self.workdir), "lab-agy")
        self.assertTrue(result.ok, result.message)
        self.assertFalse(dup.ok)
        self.assertIn("@lab-agy", dup.message)
        [(argv, name, _where, _close)] = self.zellij.opened
        self.assertEqual((bare(argv), name), ([str(self.agy), "--server"], "agy new @lab-agy"))
        self.zellij.renamed.clear()
        self.zellij.pane_list = [{"id": 9, "is_plugin": False, "title": name}]
        self.rows()
        self.assertEqual(self.zellij.renamed, [])
        add_conversation(self.app_data, CONVERSATION, self.workdir, "Fix the parser")
        with window_holding(CONVERSATION, self.app_data), \
                mock.patch.object(agy_server, "conversation_hosted_by_server", return_value=True):
            row = self.rows()[CONVERSATION]
            self.assertEqual(row.state, sessions.ATTACHED)
            self.assertEqual(row.address, "lab-agy")
        self.assertEqual(self.zellij.renamed[0], ("terminal_9", "agy 2b226add @lab-agy"))
        from harness_reins.store import link
        self.assertEqual(link.load_session(self.root, "lab-agy")["session"], CONVERSATION)

    def test_a_collaborator_in_agy_starts_on_server_without_reins_wait_hint(self) -> None:
        add_conversation(self.app_data, OTHER, self.workdir, "plots")
        self.rows()
        self.new_pane_creates(CONVERSATION)
        with mock.patch.object(agy_server, "supports_server", return_value=True), \
                mock.patch.object(agy_server, "ensure_server", return_value=self.server_ready):
            result = self.backend.start_collaborator(OTHER, "agy", str(self.workdir), "review it")
        self.assertTrue(result.ok, result.message)
        self.assertNotIn("reins wait", result.message)
        [(argv, _name, _where, _close)] = self.zellij.opened
        self.assertEqual(bare(argv)[:3], [str(self.agy), "--server", "--prompt-interactive"])
        self.assertIn("Your first task: review it", bare(argv)[3])
        register = [argv[argv.index("register") + 1:] for argv in self.ran if "register" in argv]
        self.assertIn(CONVERSATION, register[-1])
        from harness_reins.store import link
        self.assertEqual(link.load_session(self.root, register[-1][0])["coordinator"], register[0][0])


if __name__ == "__main__":
    unittest.main()
