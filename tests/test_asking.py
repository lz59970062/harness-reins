"""A Claude Code session held by a choice dialog: recorded by a hook, told to senders and to its Telegram bridge."""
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
        window = mock.patch.object(claude_session, "open_window", return_value=4242)
        self.window = window.start()
        self.addCleanup(window.stop)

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
        self.window.return_value = None
        self.assertIsNone(asking.waiting(self.queue, SESSION))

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

    def test_a_sender_is_told(self) -> None:
        self.register()
        self.assertIsNone(asking.note(self.queue, "trainer"))
        asking.record(self.queue, self.hook_input())
        self.assertIn("How many GPUs?", asking.note(self.queue, "trainer"))
        self.assertIsNone(asking.note(self.queue, "nobody"))

    def test_the_bound_bridge_gets_the_question_once_after_a_minute(self) -> None:
        self.register()
        link.save_bridge(self.queue, {"schema": BRIDGE_SCHEMA, "name": "sec", "kind": "telegram", "to": "trainer", "chat": 1001, "as": "me"})
        link.save_bridge(self.queue, {"schema": BRIDGE_SCHEMA, "name": "other", "kind": "telegram", "to": "elsewhere", "chat": 1002, "as": "me"})
        asking.record(self.queue, self.hook_input())
        outbox = link.outbox(self.queue, "sec")
        asking.step(self.queue)
        self.assertEqual(link.spool_files(outbox), [])  # someone at the terminal would have answered by now
        later = asking.waiting(self.queue, SESSION)["at"] + asking.TELL_AFTER + 1
        asking.step(self.queue, now=later)
        asking.step(self.queue, now=later + 60)
        sent = [json.loads(path.read_text()) for path in link.spool_files(outbox)]
        self.assertEqual(len(sent), 1)
        self.assertIn("How many GPUs?\n- 4\n- 8", sent[0]["text"])
        self.assertTrue(rules.is_message_id(sent[0]["id"]))
        self.assertEqual(link.spool_files(link.outbox(self.queue, "other")), [])

    def test_an_answered_question_is_not_forwarded(self) -> None:
        self.register()
        link.save_bridge(self.queue, {"schema": BRIDGE_SCHEMA, "name": "sec", "kind": "telegram", "to": "trainer", "chat": 1001, "as": "me"})
        asking.record(self.queue, self.hook_input())
        self.answer()
        asking.step(self.queue, now=asking.time.time() + asking.TELL_AFTER + 1)
        self.assertEqual(link.spool_files(link.outbox(self.queue, "sec")), [])


if __name__ == "__main__":
    unittest.main()
