"""A Claude Code session held by a dialog: read from its record, told to senders and to its Telegram bridge."""
from __future__ import annotations

import argparse
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from harness_reins.core import messages as rules
from harness_reins.store.link import BRIDGE_SCHEMA
from harness_reins.engine import asking
from harness_reins.harness.claude import session as claude_session
from harness_reins.store import link

SESSION = "4f1c2d3e-0000-4000-8000-000000000001"
TOOL_USE = "toolu_01ABCdef"
QUESTION = {"questions": [{"question": "How many GPUs?", "header": "GPUs", "multiSelect": False,
                           "options": [{"label": "4", "description": ""}, {"label": "8", "description": ""}]}]}


class AskingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        self.queue = Path(self.home.name) / "queue"
        self.queue.mkdir()
        self.transcript = Path(self.home.name) / "t.jsonl"
        self.transcript.write_text(json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": TOOL_USE, "name": "AskUserQuestion", "input": QUESTION}]}}) + "\n")
        self.since = 1_800_000_000.0
        window = mock.patch.object(claude_session, "waiting_for",
                                   return_value=claude_session.Waiting("input needed", self.since))
        self.window = window.start()
        self.addCleanup(window.stop)
        opened = mock.patch.object(claude_session, "open_window", return_value=4242)
        self.opened = opened.start()
        self.addCleanup(opened.stop)

    def hook_input(self, **changes: object) -> dict:
        data = {"session_id": SESSION, "transcript_path": str(self.transcript), "hook_event_name": "PreToolUse",
                "tool_name": "AskUserQuestion", "tool_use_id": TOOL_USE, "tool_input": QUESTION}
        data.update(changes)
        return data

    def append(self, entry: dict) -> None:
        with self.transcript.open("a") as handle:
            handle.write(json.dumps(entry, separators=(",", ":")) + "\n")

    def answer(self) -> None:
        self.append({"type": "user", "message": {"content": [
            {"type": "tool_result", "content": "User has answered: 8", "tool_use_id": TOOL_USE}]}})

    def register(self, name: str = "trainer") -> None:
        link.save_session(self.queue, {"schema": rules.SESSION_SCHEMA, "name": name, "harness": "claude",
                                       "session": SESSION, "cwd": self.home.name, "registered_at": "x", "route": None})

    def test_open_until_the_transcript_holds_the_answer(self) -> None:
        asking.record(self.queue, self.hook_input())
        self.assertEqual(asking.waiting(self.queue, SESSION)["questions"][0]["options"], ["4", "8"])
        # Bookkeeping that names the tool use is not an answer.
        self.append({"type": "data-flow-records", "records": [{"tool_name": "AskUserQuestion", "tool_use_id": TOOL_USE}]})
        self.assertIsNotNone(asking.waiting(self.queue, SESSION))
        self.answer()
        self.assertIsNone(asking.waiting(self.queue, SESSION))
        self.assertFalse((self.queue / "asking" / f"{SESSION}.json").exists())

    def test_a_closed_window_waits_on_nothing(self) -> None:
        asking.record(self.queue, self.hook_input())
        self.opened.return_value = None
        self.assertIsNone(asking.waiting(self.queue, SESSION))

    def test_a_question_survives_until_claude_code_says_it_waits(self) -> None:
        # The hook runs before the dialog is up, so a look in between must not throw the question away.
        self.register()
        asking.record(self.queue, self.hook_input())
        self.window.return_value = None
        self.assertIsNone(asking.note(self.queue, "trainer"))
        asking.step(self.queue, now=self.since + 600)
        self.window.return_value = claude_session.Waiting("input needed", self.since)
        self.assertIn("How many GPUs?", asking.note(self.queue, "trainer"))

    def test_other_tools_and_bad_input_are_not_recorded(self) -> None:
        asking.record(self.queue, self.hook_input(tool_name="Bash"))
        asking.record(self.queue, self.hook_input(session_id="../x"))
        asking.record(self.queue, self.hook_input(transcript_path=str(self.transcript) + ".missing"))
        self.assertFalse((self.queue / "asking").exists())

    def test_the_hook_records_and_returns_at_once(self) -> None:
        args = argparse.Namespace(queue_dir=str(self.queue), poll_interval=1.0, asking=True)
        with mock.patch("sys.stdin", io.StringIO(json.dumps(self.hook_input()))):
            self.assertEqual(asking.hook(args), 0)
        self.assertIsNotNone(asking.waiting(self.queue, SESSION))

    def run_hook(self, **changes: object) -> str:
        args = argparse.Namespace(queue_dir=str(self.queue), poll_interval=1.0, asking=True)
        out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(json.dumps(self.hook_input(**changes)))), \
                mock.patch("sys.stdout", out):
            self.assertEqual(asking.hook(args), 0)
        return out.getvalue()

    def test_a_dialog_is_refused_where_nobody_can_answer_it(self) -> None:
        # A session Reins does not know opens its dialog as usual.
        self.assertIsNone(asking.refusal(self.queue, SESSION))
        # A session that works with Reins asks in words instead, even at a plain terminal window.
        self.register()
        decision = json.loads(self.run_hook())["hookSpecificOutput"]
        self.assertEqual(decision["permissionDecision"], "deny")
        self.assertIn("without dialogs", decision["permissionDecisionReason"])
        # Reached through Telegram, even the main session gets none, plan mode included.
        link.save_bridge(self.queue, {"schema": BRIDGE_SCHEMA, "name": "sec", "kind": "telegram", "to": "trainer",
                                      "chat": 1001, "as": "me"})
        for tool in ("AskUserQuestion", "EnterPlanMode"):
            decision = json.loads(self.run_hook(tool_name=tool))["hookSpecificOutput"]
            self.assertEqual(decision["permissionDecision"], "deny")
            self.assertIn("Telegram (bridge sec)", decision["permissionDecisionReason"])
            self.assertIn("reins send me@sec", decision["permissionDecisionReason"])
        # A session with a coordinator gets none wherever it is, and is told whom to ask.
        link.remove_bridge(self.queue, "sec")
        self.assertIn("without dialogs", asking.refusal(self.queue, SESSION))  # the root of a team, or on its own
        link.save_session(self.queue, {"schema": rules.SESSION_SCHEMA, "name": "helper", "harness": "claude",
                                       "session": SESSION, "cwd": self.home.name, "registered_at": "x", "route": None,
                                       "coordinator": "lead@gpu"})
        reason = asking.refusal(self.queue, SESSION)
        self.assertIn("Ask @lead@gpu with `reins send lead@gpu`", reason)
        decision = json.loads(self.run_hook(tool_name="AskUserQuestion"))["hookSpecificOutput"]
        self.assertEqual(decision["permissionDecision"], "deny")
        self.assertIsNone(asking.refusal(self.queue, "another-session"))

    def test_a_sender_is_told(self) -> None:
        self.register()
        self.window.return_value = None
        self.assertIsNone(asking.note(self.queue, "trainer"))
        self.window.return_value = claude_session.Waiting("input needed", self.since)
        # A permission prompt: no question recorded, Claude Code's own words.
        self.assertIn("(input needed)", asking.note(self.queue, "trainer"))
        asking.record(self.queue, self.hook_input())
        self.assertIn("How many GPUs?", asking.note(self.queue, "trainer"))
        self.assertIsNone(asking.note(self.queue, "nobody"))

    def bridges(self) -> None:
        self.register()
        link.save_bridge(self.queue, {"schema": BRIDGE_SCHEMA, "name": "sec", "kind": "telegram", "to": "trainer", "chat": 1001, "as": "me"})
        link.save_bridge(self.queue, {"schema": BRIDGE_SCHEMA, "name": "other", "kind": "telegram", "to": "elsewhere", "chat": 1002, "as": "me"})

    def sent(self, bridge: str = "sec") -> list[dict]:
        return [json.loads(path.read_text()) for path in link.spool_files(link.outbox(self.queue, bridge))]

    def test_the_bound_bridge_gets_the_question_once_after_a_minute(self) -> None:
        self.bridges()
        asking.record(self.queue, self.hook_input())
        asking.step(self.queue, now=self.since + 5)
        self.assertEqual(self.sent(), [])  # someone at the terminal would have answered by now
        later = self.since + asking.TELL_AFTER + 1
        asking.step(self.queue, now=later)
        asking.step(self.queue, now=later + 60)
        sent = self.sent()
        self.assertEqual(len(sent), 1)
        self.assertIn("How many GPUs?\n- 4\n- 8", sent[0]["text"])
        self.assertTrue(rules.is_message_id(sent[0]["id"]))
        self.assertEqual(self.sent("other"), [])

    def test_a_permission_prompt_is_told_and_so_is_the_next_dialog(self) -> None:
        self.bridges()
        later = self.since + asking.TELL_AFTER + 1
        asking.step(self.queue, now=later)
        self.assertIn("(input needed)", self.sent()[0]["text"])
        self.window.return_value = claude_session.Waiting("dialog open", later + 100)
        asking.step(self.queue, now=later + 200)
        self.assertEqual(sorted("(dialog open)" in item["text"] for item in self.sent()), [False, True])

    def test_a_damaged_marker_is_replaced_and_the_tower_looks_only_now_and_then(self) -> None:
        self.bridges()
        (self.queue / "asking").mkdir()
        (self.queue / "asking" / "sec.told").write_bytes(b"\xff\xfe")
        asking.step(self.queue, now=self.since + asking.TELL_AFTER + 1)
        self.assertEqual(len(self.sent()), 1)
        self.assertEqual((self.queue / "asking" / "sec.told").read_text(), f"{SESSION} {self.since}")
        with mock.patch.object(asking, "_looked", 0.0), mock.patch.object(asking.time, "time", return_value=1e10), \
                mock.patch.object(asking.link, "bridges", return_value=[]) as bridges:
            asking.step(self.queue)
            asking.step(self.queue)
        self.assertEqual(bridges.call_count, 1)

    def test_nothing_is_told_once_it_is_answered(self) -> None:
        self.bridges()
        asking.record(self.queue, self.hook_input())
        self.answer()
        self.window.return_value = None
        asking.step(self.queue, now=self.since + asking.TELL_AFTER + 1)
        self.assertEqual(self.sent(), [])
        self.assertFalse((self.queue / "asking" / f"{SESSION}.json").exists())


if __name__ == "__main__":
    unittest.main()
