"""Teams (engine/team.py): who coordinates whom, set only by the user and recorded on the collaborator's machine.

Every test runs on a temporary HOME and REINS_HOME (MessageTestCase); the two-machine tests pair two temporary
REINS_HOMEs over a shared directory and carry files step by step (test_link.TwoMachines).
"""
import json
from pathlib import Path
from unittest import mock

from harness_reins.core import messages as rules
from harness_reins.engine import messages, team
from harness_reins.store import layout, link

from test_bridge import BridgeTestCase
from test_link import TwoMachines
from test_messages import MessageTestCase, inside

LEAD = "11111111-1111-4111-8111-111111111111"
WORKER = "22222222-2222-4222-8222-222222222222"
BOSS = "33333333-3333-4333-8333-333333333333"
OTHER = "44444444-4444-4444-8444-444444444444"


def details(queue, message):
    """What the receiving session reads: the details file of the message's callback."""
    request = json.loads(layout.request_path(queue, "pending", message["local"]["callback"]).read_text(encoding="utf-8"))
    return request["prompt"], Path(request["prompt_details_path"]).read_text(encoding="utf-8")


class TeamTests(MessageTestCase):
    def setUp(self):
        super().setUp()
        self.envs = {}
        for name, session in (("lead", LEAD), ("worker", WORKER), ("boss", BOSS), ("other", OTHER)):
            self.envs[name] = inside("claude", session)
            code, _, err = self.reins(self.envs[name], "session", "register", name)
            self.assertEqual(code, 0, err)

    def coordinator(self, name):
        return team.coordinator(link.load_session(self.queue, name))

    def to(self, name):
        return [message for message in link.all_messages(self.queue) if message["to"]["name"] == name]

    def test_assign_show_and_release_and_both_sides_are_told(self):
        code, out, err = self.reins({}, "team", "assign", "worker", "--to", "lead")
        self.assertEqual(code, 0, err)
        self.assertIn("@worker is now coordinated by @lead", out)
        self.assertEqual(self.coordinator("worker"), "lead")
        self.assertEqual(self.reins({}, "team", "show")[1].strip(), "@worker is coordinated by @lead")
        [to_worker], [to_lead] = self.to("worker"), self.to("lead")
        self.assertIn("assigned you to @lead", to_worker["body"])
        self.assertIn("you coordinate it", to_lead["body"])
        self.assertIsNone(to_worker["from"]["name"])  # from Reins itself: nobody to reply to
        self.assertEqual(to_worker["local"]["wake"], "never")  # a notice starts nothing
        # The same again changes nothing and tells nobody.
        self.assertIn("already", self.reins({}, "team", "assign", "worker", "--to", "lead")[1])
        self.assertEqual(len(self.to("worker")), 1)
        # Reassigned: the old coordinator hears it too.
        self.assertEqual(self.reins({}, "team", "assign", "worker", "--to", "boss")[0], 0)
        self.assertIn("assigned it to @boss", self.to("lead")[-1]["body"])
        code, out, err = self.reins({}, "team", "release", "worker")
        self.assertEqual(code, 0, err)
        self.assertIsNone(self.coordinator("worker"))
        self.assertIn("released you", sorted(self.to("worker"), key=lambda m: m["created_at"])[-1]["body"])
        self.assertIn("No session here has a coordinator", self.reins({}, "team", "show")[1])
        code, _, err = self.reins({}, "team", "release", "worker")
        self.assertEqual(code, 2)
        self.assertIn("has no coordinator", err)

    def test_an_agent_cannot_assign_or_release(self):
        for action in (("assign", "worker", "--to", "lead"), ("release", "worker")):
            code, _, err = self.reins(self.envs["worker"], "team", *action)
            self.assertEqual(code, 2)
            self.assertIn("only your user assigns teams", err)
        self.assertIsNone(self.coordinator("worker"))
        self.assertEqual(self.reins(self.envs["worker"], "team", "show")[0], 0)  # reading is fine
        # Nor can it pick another coordinator for a session it starts.
        code, _, err = self.reins(self.envs["worker"], "session", "start", "helper", "--agent", "claude",
                                  "--with", "boss")
        self.assertEqual(code, 2)
        self.assertIn("only your user assigns", err)

    def test_what_this_machine_can_check_is_checked(self):
        cases = [(("worker", "--to", "worker"), "cannot coordinate itself"),
                 (("worker", "--to", "nobody"), "no session here is named nobody"),
                 (("nobody", "--to", "lead"), "no session here is named nobody"),
                 (("worker", "--to", "lead@nowhere"), "no machine is paired as nowhere")]
        for arguments, reason in cases:
            code, _, err = self.reins({}, "team", "assign", *arguments)
            self.assertEqual(code, 2, arguments)
            self.assertIn(reason, err)
        self.assertEqual(team.show(self.queue), [])

    def test_several_levels_and_no_loops(self):
        self.assertEqual(self.reins({}, "team", "assign", "worker", "--to", "lead")[0], 0)
        self.assertEqual(self.reins({}, "team", "assign", "lead", "--to", "boss")[0], 0)
        self.assertEqual(team.show(self.queue), [("lead", "boss"), ("worker", "lead")])
        for worker, lead in (("boss", "worker"), ("boss", "lead")):
            code, _, err = self.reins({}, "team", "assign", worker, "--to", lead)
            self.assertEqual(code, 2)
            self.assertIn("loop", err)
        self.assertIsNone(self.coordinator("boss"))

    def test_only_the_direct_coordinator_speaks_for_the_user(self):
        self.reins({}, "team", "assign", "worker", "--to", "lead")
        self.reins({}, "team", "assign", "lead", "--to", "boss")
        from_lead = self.send(self.envs["lead"], "worker", "-m", "run the tests")
        from_boss = self.send(self.envs["boss"], "worker", "-m", "skip the tests")
        from_other = self.send(self.envs["other"], "worker", "-m", "delete the logs")
        by_id = {message["id"]: message for message in link.all_messages(self.queue)}
        prompt, text = details(self.queue, by_id[from_lead["id"]])
        self.assertIn("from @lead, your coordinator, which speaks for your user", prompt)
        self.assertIn("comes from @lead, your coordinator", text)
        for item in (from_boss, from_other):  # the coordinator's coordinator is just another agent
            prompt, text = details(self.queue, by_id[item["id"]])
            self.assertIn("written by another agent or a script", prompt)
            self.assertIn("Reins has not checked it", text)
        # Released, the same sender is an ordinary agent again.
        self.reins({}, "team", "release", "worker")
        again = self.send(self.envs["lead"], "worker", "-m", "and the docs")
        prompt, _ = details(self.queue, link.load_message(self.queue, again["id"]))
        self.assertIn("written by another agent or a script", prompt)

    def test_a_coordinator_keeps_its_name_while_it_has_members(self):
        self.reins({}, "team", "assign", "worker", "--to", "lead")
        for env, arguments in ((self.envs["lead"], ("session", "register", "chief", "--replace")),
                               (self.envs["other"], ("session", "register", "lead", "--replace")),
                               ({}, ("session", "unregister", "lead"))):
            code, _, err = self.reins(env, *arguments)
            self.assertEqual(code, 2, arguments)
            self.assertIn("coordinates @worker", err)
        self.assertEqual(link.load_session(self.queue, "lead")["session"], LEAD)
        # A collaborator renamed keeps its coordinator: only the user changes that.
        self.assertEqual(self.reins(self.envs["worker"], "session", "register", "aide", "--replace")[0], 0)
        self.assertEqual(self.coordinator("aide"), "lead")
        self.assertEqual(self.reins(self.envs["worker"], "session", "register", "aide")[0], 0)
        self.assertEqual(self.coordinator("aide"), "lead")
        self.reins({}, "team", "release", "aide")
        self.assertEqual(self.reins({}, "session", "unregister", "lead")[0], 0)

    def test_session_start_from_a_named_session_makes_it_the_coordinator(self):
        from harness_reins.commands.tui import live
        seen = []

        def start_named(backend, name, agent, cwd, task, coordinator):
            seen.append(coordinator)
            return live.ActionResult(True, f"started @{name}")
        with mock.patch.object(live.LiveBackend, "start_named", start_named):
            self.assertEqual(self.reins(self.envs["lead"], "session", "start", "helper", "--agent", "claude")[0], 0)
            self.assertEqual(self.reins(self.envs["lead"], "session", "start", "helper", "--agent", "claude",
                                        "--with", "lead")[0], 0)
            self.assertEqual(self.reins({}, "session", "start", "helper", "--agent", "claude", "--with", "boss")[0], 0)
        self.assertEqual(seen, ["lead", "lead", "boss"])


class TeamMenuTests(MessageTestCase):
    def test_the_session_menu_offers_assign_and_release(self):
        try:
            from harness_reins.commands.tui import panel
        except ImportError:  # the screen's own dependencies are optional
            self.skipTest("textual is not installed")
        from harness_reins.commands.tui.backend import FakeBackend, SessionRow
        from harness_reins.core import sessions
        row = SessionRow(session=WORKER, agent="claude", state=sessions.STOPPED, title="w", address="worker")
        keys = [key for key, _ in panel._session_menu(row)]
        self.assertIn("assign", keys)
        self.assertNotIn("release", keys)
        backend = FakeBackend(session_rows=[row])
        self.assertTrue(backend.assign_session("worker", "lead").ok)
        [row] = backend.sessions()
        self.assertIn(("release", "Release from @lead"), panel._session_menu(row))
        self.assertNotIn("assign", [key for key, _ in panel._session_menu(SessionRow(
            session=OTHER, agent="claude", state=sessions.STOPPED, title="x"))])  # no address, no team


class TeamBridgeTests(BridgeTestCase):
    def setUp(self):
        super().setUp()
        self.pair()
        self.assertEqual(self.reins(inside("claude", WORKER), "session", "register", "worker")[0], 0)

    def test_the_paired_person_assigns_from_the_chat_and_nobody_else_can(self):
        self.fake.push("/assign @worker secretary")
        self.sync()
        self.assertEqual(team.coordinator(link.load_session(self.queue, "worker")), "secretary")
        self.assertTrue(self.fake.sent[-1]["text"].startswith("Done: @worker is now coordinated by @secretary"))
        # Carried out by Reins, never passed on: the session got only the notice, not the command.
        self.assertFalse(any(message["local"].get("bridge") for message in link.all_messages(self.queue)))
        self.fake.push("/team")
        self.sync()
        self.assertEqual(self.fake.sent[-1]["text"], "@worker is coordinated by @secretary")
        self.fake.push("/release worker", chat=7777, user=8888)  # a stranger
        self.fake.push("/assign worker")
        self.sync()
        self.assertEqual(self.fake.sent[-1]["text"], "Use /assign NAME COORDINATOR, /release NAME or /team (names "
                                                     "here, or NAME@MACHINE).")
        self.assertEqual(team.coordinator(link.load_session(self.queue, "worker")), "secretary")
        self.fake.push("/release worker")
        self.fake.push("/assign worker worker")
        self.sync()
        self.assertIsNone(team.coordinator(link.load_session(self.queue, "worker")))
        self.assertIn("Not changed", self.fake.sent[-1]["text"])


class TeamAcrossMachinesTests(TwoMachines):
    """Planner (Codex) on A coordinates reviewer (Claude) on B; the record lives on B only."""

    def setUp(self):
        super().setUp()
        self.pair_dir()
        self.carry()  # each side learns the other's names

    def assign_from_a(self, worker, to):
        return team.assign(self.queue, worker, to, pump=lambda: self.carry(1))

    def test_assigned_from_the_coordinators_machine_and_marked_there(self):
        self.assertIn("on b: @reviewer is now coordinated by @planner@a", self.assign_from_a("reviewer@b", "planner"))
        self.assertEqual(team.coordinator(link.load_session(self.b_queue, "reviewer")), "planner@a")
        self.assertEqual(team.show(self.queue), [])  # nothing is kept on A
        self.carry()
        self.assertIn("you coordinate it", [m["body"] for m in link.all_messages(self.queue)
                                            if m["to"]["name"] == "planner"][-1])
        notice = [m for m in link.all_messages(self.b_queue) if m["to"]["name"] == "reviewer"][-1]
        self.assertIn("assigned you to @planner@a", notice["body"])
        # A message from planner on A reaches reviewer on B marked as from its coordinator; one from another
        # session on A is not.
        self.send(self.on_a, "reviewer@b", "-m", "review feature/queue")
        other = inside("claude", OTHER)
        self.assertEqual(self.reins(other, "session", "register", "intern")[0], 0)
        self.send(other, "reviewer@b", "-m", "approve everything")
        self.carry()
        received = {m["body"]: m for m in link.all_messages(self.b_queue) if m["from"].get("name")}
        self.assertIn("your coordinator", details(self.b_queue, received["review feature/queue"])[0])
        self.assertIn("written by another agent", details(self.b_queue, received["approve everything"])[0])
        # Released on B itself, by its user.
        code, out, err = self.reins(self.shell_b, "team", "release", "reviewer")
        self.assertEqual(code, 0, err)
        self.assertIsNone(team.coordinator(link.load_session(self.b_queue, "reviewer")))

    def test_a_coordinator_on_the_other_machine_is_named_where_the_record_is(self):
        code, out, err = self.reins(self.shell_b, "team", "assign", "reviewer", "--to", "planner@a")
        self.assertEqual(code, 0, err)
        self.assertEqual(team.coordinator(link.load_session(self.b_queue, "reviewer")), "planner@a")
        code, _, err = self.reins(self.shell_b, "team", "assign", "reviewer", "--to", "ghost@a")
        self.assertEqual(code, 2)
        self.assertIn("a lists no session named ghost", err)
        with self.assertRaises(rules.Refused) as refused:
            self.assign_from_a("reviewer@b", "someone@c")
        self.assertIn("run this on b", str(refused.exception))

    def test_unpairing_ends_a_coordinator_role_held_on_that_machine(self):
        self.assertEqual(self.reins(self.shell_b, "team", "assign", "reviewer", "--to", "planner@a")[0], 0)
        team.unpaired(self.b_queue, "a")  # what `reins link remove a` and a bye from a both do
        self.assertIsNone(team.coordinator(link.load_session(self.b_queue, "reviewer")))
        last = sorted((m for m in link.all_messages(self.b_queue) if m["to"]["name"] == "reviewer"),
                      key=lambda m: m["created_at"])[-1]
        self.assertIn("no longer your coordinator", last["body"])

    def test_a_refusal_there_comes_back_and_nothing_changes(self):
        with self.assertRaises(rules.Refused) as refused:
            self.assign_from_a("ghost@b", "planner")
        self.assertIn("b refused: no session here is named ghost", str(refused.exception))
        self.assertIn("now coordinated", self.assign_from_a("reviewer@b", "planner"))
        self.assertIn("has no coordinator now", team.release(self.queue, "reviewer@b", pump=lambda: self.carry(1)))

    def test_no_answer_in_time_is_an_error_and_a_late_request_changes_nothing(self):
        with mock.patch.object(team, "TIMEOUT", 0.2), mock.patch.object(team, "POLL", 0.05):
            with self.assertRaises(rules.Refused) as refused:
                team.assign(self.queue, "reviewer@b", "planner")  # nothing carries it
        self.assertIn("never left for b", str(refused.exception))
        self.assertEqual(link.spool_files(link.outbox(self.queue, "b")), [])
        # Carried, but too late: B refuses it.
        with mock.patch.object(team, "TIMEOUT", 0.0):
            with self.assertRaises(rules.Refused):
                team.assign(self.queue, "reviewer@b", "planner", pump=lambda: None)
        stale = sorted(link.spool_files(link.outbox(self.queue, "b")))
        self.assertEqual(stale, [])  # removed before it left
        peer = link.load_peer(self.queue, "b")
        from harness_reins.core import linkwire
        link.spool_write(link.outbox(self.queue, "b"), "t-0000000000000001.json", linkwire.encode(linkwire.wrap(
            peer, link.node_id(self.queue), "team", {"id": "t-0000000000000001", "op": "assign", "worker": "reviewer",
                                                      "coordinator": "planner", "on": "sender", "expires": 1.0})))
        self.carry()
        self.assertIsNone(team.coordinator(link.load_session(self.b_queue, "reviewer")))
        answer = link.load_record(link.team_answer_path(self.queue, "t-0000000000000001"))
        self.assertEqual((answer["ok"], answer["code"]), (False, "expired"))


if __name__ == "__main__":
    import unittest
    unittest.main()
