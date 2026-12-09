"""--expect-reply: the sender is reminded once when no answer has come back in time.

Every test runs on a temporary HOME and REINS_HOME (MessageTestCase); the two-machine tests pair two temporary
REINS_HOMEs over a shared directory (test_link.TwoMachines), and the bridge test talks to a fake Telegram.
"""
import json
import time

from harness_reins.core import messages as rules
from harness_reins.engine import messages
from harness_reins.store import link

from test_bridge import BridgeTestCase
from test_link import TwoMachines
from test_messages import MessageTestCase, inside

LEAD = "11111111-1111-4111-8111-111111111111"
WORKER = "22222222-2222-4222-8222-222222222222"
HOUR = 3600


def reminders(queue, name):
    return [m for m in link.all_messages(queue)
            if m["to"]["name"] == name and m["subject"].startswith("No reply from")]


class WaitTests(MessageTestCase):
    def test_waits_are_read_and_shown_as_given(self):
        self.assertEqual(rules.parse_wait("30m"), 1800.0)
        self.assertEqual(rules.parse_wait("4h"), 4 * HOUR)
        self.assertEqual(rules.parse_wait("2d"), 2 * 86400)
        for bad in ("0m", "5", "5s", "1.5h", "31d", "-1h"):
            with self.assertRaises(ValueError):
                rules.parse_wait(bad)
        self.assertEqual([rules.wait_text(rules.parse_wait(v)) for v in ("30m", "90m", "4h", "2d")],
                         ["30m", "90m", "4h", "2d"])
        code, _, err = self.reins({}, "send", "x", "--expect-reply", "soon", "-m", "hi")
        self.assertEqual(code, 2)
        self.assertIn("is not a wait like 30m", err)


class ExpectReplyTests(MessageTestCase):
    def setUp(self):
        super().setUp()
        self.lead, self.worker = inside("claude", LEAD), inside("claude", WORKER)
        self.assertEqual(self.reins(self.lead, "session", "register", "lead")[0], 0)
        self.assertEqual(self.reins(self.worker, "session", "register", "worker")[0], 0)

    def test_no_answer_in_time_reminds_the_sender_once(self):
        item = self.send(self.lead, "worker", "--expect-reply", "30m", "-m", "run the parser tests")
        start = time.time()
        messages.maintain(self.queue, now=start + 29 * 60)
        self.assertEqual(reminders(self.queue, "lead"), [])
        messages.maintain(self.queue, now=start + 31 * 60)
        [reminder] = reminders(self.queue, "lead")
        self.assertEqual(reminder["subject"], "No reply from @worker yet")
        self.assertIn(f"Your message {item['id']} to @worker", reminder["body"])
        self.assertIn("no reply for 30m", reminder["body"])
        self.assertIn("It is queued there", reminder["body"])
        self.assertIsNone(reminder["from"]["name"])  # from Reins itself
        self.assertEqual(reminder["local"]["wake"], "resume")  # it is meant to reach the sender
        messages.maintain(self.queue, now=start + 2 * HOUR)
        self.assertEqual(len(reminders(self.queue, "lead")), 1)  # once only
        self.assertEqual(reminders(self.queue, "worker"), [])

    def test_an_answer_in_the_thread_means_no_reminder(self):
        item = self.send(self.lead, "worker", "--expect-reply", "30m", "-m", "run the parser tests")
        code, _, err = self.reins(self.worker, "reply", item["id"], "-m", "all pass")
        self.assertEqual(code, 0, err)
        messages.maintain(self.queue, now=time.time() + HOUR)
        self.assertEqual(reminders(self.queue, "lead"), [])

    def test_an_unrelated_message_is_no_answer(self):
        self.send(self.lead, "worker", "--expect-reply", "30m", "-m", "run the parser tests")
        self.send(self.worker, "lead", "-m", "unrelated news")  # a thread of its own
        messages.maintain(self.queue, now=time.time() + HOUR)
        self.assertEqual(len(reminders(self.queue, "lead")), 1)

    def test_a_shell_has_nobody_to_remind(self):
        code, _, err = self.reins({}, "send", "worker", "--expect-reply", "30m", "-m", "hi")
        self.assertEqual(code, 2)
        self.assertIn("a shell has none to remind; nothing was sent", err)
        self.assertEqual(link.all_messages(self.queue), [])

    def test_a_reminder_to_a_session_gone_since_is_dropped_with_a_warning(self):
        item = self.send(self.lead, "worker", "--expect-reply", "30m", "-m", "hi")
        self.assertEqual(self.reins({}, "session", "unregister", "lead")[0], 0)
        messages.maintain(self.queue, now=time.time() + HOUR)
        self.assertEqual(reminders(self.queue, "lead"), [])
        self.assertIsNotNone(link.load_message(self.queue, item["id"])["local"]["remind"]["done"])  # not tried again


class ExpectReplyAcrossMachinesTests(TwoMachines):
    """Planner on A waits for reviewer on B; only A knows it waits."""

    def setUp(self):
        super().setUp()
        self.pair_dir()

    def test_no_answer_from_the_other_machine_reminds_the_sender_here(self):
        item = self.send(self.on_a, "reviewer@b", "--expect-reply", "1h", "-m", "review feature/queue")
        self.carry()
        [received] = link.all_messages(self.b_queue)
        self.assertNotIn("remind", json.dumps(received))  # the other machine never sees the wait
        messages.maintain(self.b_queue, now=time.time() + 2 * HOUR)
        self.assertEqual(link.all_messages(self.b_queue), [received])  # B reminds nobody
        messages.maintain(self.queue, now=time.time() + 2 * HOUR)
        [reminder] = reminders(self.queue, "planner")
        self.assertEqual(reminder["subject"], "No reply from @reviewer@b yet")
        self.assertIn("no reply for 1h", reminder["body"])
        self.assertIn("reins send reviewer@b", reminder["body"])

    def test_a_reply_from_the_other_machine_means_no_reminder(self):
        item = self.send(self.on_a, "reviewer@b", "--expect-reply", "1h", "-m", "review feature/queue")
        self.carry()
        [received] = link.all_messages(self.b_queue)
        code, _, err = self.reins(self.on_b, "reply", received["id"], "-m", "looks fine")
        self.assertEqual(code, 0, err)
        self.carry()
        messages.maintain(self.queue, now=time.time() + 2 * HOUR)
        self.assertEqual(reminders(self.queue, "planner"), [])
        self.assertEqual(link.load_sent(self.queue, item["id"])["sent"]["remind"].get("done"), None)

    def test_the_other_machine_can_wait_for_an_answer_from_here_too(self):
        self.carry()
        item = self.send(self.on_b, "planner@a", "--expect-reply", "30m", "-m", "which branch?")
        self.carry()
        messages.maintain(self.b_queue, now=time.time() + HOUR)
        [reminder] = reminders(self.b_queue, "reviewer")
        self.assertIn(item["id"], reminder["body"])


class ExpectReplyBridgeTests(BridgeTestCase):
    def test_a_person_who_answers_in_the_chat_is_not_chased(self):
        self.pair()
        code, out, err = self.reins(self.secretary, "send", "me@sec", "--expect-reply", "4h", "-m", "Deploy now?")
        self.assertEqual(code, 0, err)
        self.sync()
        messages.maintain(self.queue, now=time.time() + 5 * HOUR)
        [reminder] = reminders(self.queue, "secretary")
        self.assertEqual(reminder["subject"], "No reply from @me@sec yet")
        code, out, err = self.reins(self.secretary, "send", "me@sec", "--expect-reply", "4h", "-m", "Roll back?")
        self.assertEqual(code, 0, err)
        self.sync()
        self.fake.push("yes, roll back", reply_to=self.fake.sent[-1]["message_id"])
        self.sync()
        messages.maintain(self.queue, now=time.time() + 5 * HOUR)
        self.assertEqual(len(reminders(self.queue, "secretary")), 1)
        # Typed into the chat without the app's reply: still an answer from that person.
        code, out, err = self.reins(self.secretary, "send", "me@sec", "--expect-reply", "4h", "-m", "Notify the team?")
        self.assertEqual(code, 0, err)
        self.sync()
        self.fake.push("sure")
        self.sync()
        messages.maintain(self.queue, now=time.time() + 5 * HOUR)
        self.assertEqual(len(reminders(self.queue, "secretary")), 1)

    def test_a_damaged_wait_does_not_stop_the_tower(self):
        self.pair()
        code, out, err = self.reins(self.secretary, "send", "me@sec", "--json", "--expect-reply", "4h", "-m", "Deploy now?")
        self.assertEqual(code, 0, err)
        record = link.load_sent(self.queue, json.loads(out)["id"])
        record["sent"]["remind"] = {"at": "soon"}
        link.save_sent(self.queue, record)
        messages.maintain(self.queue, now=time.time() + 5 * HOUR)
        self.assertEqual(reminders(self.queue, "secretary"), [])
