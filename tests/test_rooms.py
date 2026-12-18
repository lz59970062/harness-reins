"""Rooms, relaying between machines and topics (docs/design/bridges.md, sections 13 to 15) against the fake Bot API.

The other machine is played by hand: its bot's messages are pushed as updates, and what this machine's bot
posts is read back from the fake.
"""
import json
import time

from harness_reins.core import messages as rules
from harness_reins.engine import bridge_sync, chat, messages, rooms, telegram
from harness_reins.store import layout, link
from harness_reins.store import records as queue_store

from test_bridge import BOT, CHAT, USER, BridgeTestCase
from test_messages import CLAUDE_SESSION, inside

ROOM = -100777
OTHER_BOT, OTHER_NAME, OTHER_NODE = 77, "gpu2_bot", "n-" + "b" * 32


class RoomTestCase(BridgeTestCase):
    def setUp(self):
        super().setUp()
        bridge_sync._room_sends.clear()  # the per-room minute is the poller's memory, one per test here
        self.pair()
        self.reviewer = inside("codex", "019a0000-0000-7000-8000-00000000c0de")
        self.assertEqual(self.reins(self.reviewer, "session", "register", "reviewer")[0], 0)

    def join(self, *, by=USER, forum=False, admin=False):
        (self.fake.forums.add if forum else self.fake.forums.discard)(ROOM)
        self.fake.update(my_chat_member={
            "chat": {"id": ROOM, "type": "supergroup", "title": "HQ", "is_forum": forum}, "from": {"id": by},
            "new_chat_member": {"status": "administrator" if admin else "member", "user": {"id": 42}}})
        self.sync()

    def sent_since(self, mark):
        return self.fake.sent[mark:]


class AcceptingRoomsTests(RoomTestCase):
    def test_only_a_room_the_paired_person_added_the_bot_to_is_used(self):
        self.join(by=9999)
        self.assertEqual(link.load_rooms(self.queue, "sec")["rooms"], {})
        self.assertTrue(any("someone other than the paired person" in str(a.get("reason")) for a in link.alerts(self.queue)))
        self.join()
        self.assertEqual(list(link.load_rooms(self.queue, "sec")["rooms"]), [str(ROOM)])

    def test_the_person_reaches_the_session_by_answering_the_bot_in_a_plain_group(self):
        self.join()
        self.fake.room_message("just chatting", room=ROOM)
        self.fake.room_message("from a stranger", room=ROOM, user=5555, reply_to=600)
        self.fake.room_message("this one is for you", room=ROOM, reply_to=600)
        self.sync()
        [message] = link.all_messages(self.queue)
        self.assertEqual((message["body"], message["to"]["name"], message["local"]["room"]),
                         ("this one is for you", "secretary", ROOM))
        self.assertEqual(self.reins(self.secretary, "reply", message["id"], "-m", "seen")[0], 0)
        self.sync()
        self.assertEqual(self.fake.sent[-1]["chat_id"], ROOM)

    def test_a_removed_bot_forgets_the_room_and_a_moved_room_keeps_it(self):
        self.join()
        self.fake.room_message("", room=ROOM, migrate_to_chat_id=ROOM - 1)
        self.sync()
        self.assertEqual(list(link.load_rooms(self.queue, "sec")["rooms"]), [str(ROOM - 1)])
        self.fake.update(my_chat_member={"chat": {"id": ROOM - 1, "type": "supergroup"}, "from": {"id": USER},
                                         "new_chat_member": {"status": "kicked", "user": {"id": 42}}})
        self.sync()
        self.assertEqual(link.load_rooms(self.queue, "sec")["rooms"], {})

    def test_messages_from_a_chat_app_get_the_mark_once_they_reach_the_session(self):
        own = self.fake.push("are you there?")
        self.sync()
        [message] = link.all_messages(self.queue)
        messages.report(self.queue, now=time.time())
        self.sync()
        self.assertNotIn("setMessageReaction", [sent["method"] for sent in self.fake.sent])  # still waiting
        callback = message["local"]["callback"]
        queue_store.move_request(layout.request_path(self.queue, "pending", callback), self.queue / "running")
        messages.report(self.queue, now=time.time() + 10)
        messages.report(self.queue, now=time.time() + 20)
        self.sync()
        marks = [sent for sent in self.fake.sent if sent["method"] == "setMessageReaction"]
        self.assertEqual(len(marks), 1)
        self.assertEqual((marks[0]["chat_id"], marks[0]["message_id"], marks[0]["reaction"][0]["emoji"]),
                         (CHAT, own["message_id"], telegram.MARK))


class RelayTests(RoomTestCase):
    def setUp(self):
        super().setUp()
        self.join()
        self.node = link.node_id(self.queue)

    def meet(self):
        """The other machine's bot arrives; this one greets it and takes its answer."""
        self.fake.room_message("", room=ROOM, new_chat_members=[{"id": OTHER_BOT, "is_bot": True,
                                                                  "username": OTHER_NAME}])
        self.sync()
        greeting = self.fake.sent[-1]
        hello = chat.parse_hello(greeting["text"])
        self.assertTrue(greeting["text"].startswith(f"/m@{OTHER_NAME}\n"))
        self.assertEqual(hello["node"], self.node)
        mark = len(self.fake.sent)
        self.fake.room_message(chat.hello_text("/m@reins_test_bot", OTHER_NODE, "gpu2", time.time() + 5), room=ROOM,
                               user=OTHER_BOT, bot=True, username=OTHER_NAME, reply_to=greeting["message_id"])
        self.sync()
        self.assertEqual(self.sent_since(mark), [])  # an answer to a greeting is not answered again
        machines = link.load_rooms(self.queue, "sec")["machines"]
        self.assertEqual(machines[str(OTHER_BOT)]["name"], "gpu2")

    def relay(self, to="secretary", body="please check run 7", **fields):
        message = rules.new_message(node=OTHER_NODE, sender_name="planner", sender_harness="codex", to=to,
                                    subject="run 7", body=body, refs=[], wake="never", thread=None, in_reply_to=None,
                                    hop=0, ttl_days=7, now=time.time())
        message["to"]["node"] = self.node
        message.update(fields)
        text = chat.relay_text("/m@reins_test_bot", message, "planner@gpu2", f"{to}@here")
        return message, self.fake.room_message(text, room=ROOM, user=OTHER_BOT, bot=True, username=OTHER_NAME)

    def test_machines_meet_in_the_room_and_a_relayed_message_arrives_once(self):
        self.meet()
        message, posted = self.relay()
        self.sync()
        self.fake.room_message(posted["text"], room=ROOM, user=OTHER_BOT, bot=True, username=OTHER_NAME)  # again
        self.sync()
        [arrived] = link.all_messages(self.queue)
        self.assertEqual((arrived["body"], arrived["origin_id"], rules.sender_text(arrived).split()[0]),
                         ("please check run 7", message["id"], "planner@gpu2"))
        # The answer goes back through the room, as an answer to the relayed message, one hop on.
        self.assertEqual(self.reins(self.secretary, "reply", arrived["id"], "-m", "on it")[0], 0)
        self.sync()
        answer = self.fake.sent[-1]
        self.assertEqual((answer["method"], answer["reply_parameters"]["message_id"]), ("sendMessage", posted["message_id"]))
        relayed = chat.parse_relay(answer["text"])
        self.assertTrue(answer["text"].startswith(f"/m@{OTHER_NAME}\n"))
        self.assertEqual((relayed["in_reply_to"], relayed["hop"], relayed["body"], relayed["to"]["node"]),
                         (message["id"], 1, "on it", OTHER_NODE))
        [sent] = link.all_sent(self.queue)
        self.assertEqual((sent["sent"]["state"], sent["sent"]["via"], sent["sent"]["peer"]), ("published", "sec", "gpu2"))

    def test_a_session_writes_to_a_machine_it_met_only_in_the_room(self):
        self.meet()
        code, out, err = self.reins(self.secretary, "send", "planner@gpu2", "--json", "-m", "status?")
        self.assertEqual(code, 0, err)
        self.sync()
        relayed = chat.parse_relay(self.fake.sent[-1]["text"])
        self.assertEqual((relayed["body"], relayed["to"]["name"], relayed["from"]["name"]), ("status?", "planner", "secretary"))
        code, _, err = self.reins(self.secretary, "send", "planner@nowhere", "-m", "status?")
        self.assertNotEqual(code, 0)
        self.assertIn("nowhere", err)

    def test_a_bot_not_met_and_text_for_another_bot_are_not_delivered(self):
        self.relay()  # no greeting first
        self.sync()
        self.meet()
        message, _ = self.relay()
        self.fake.updates.pop()  # the same relay, addressed to another bot
        self.fake.room_message(chat.relay_text("/m@someone_else", message, "planner@gpu2", "secretary@here"),
                               room=ROOM, user=OTHER_BOT, bot=True, username=OTHER_NAME)
        self.sync()
        self.assertEqual(link.all_messages(self.queue), [])
        self.assertTrue(any("has not met" in str(a.get("reason")) for a in link.alerts(self.queue)))

    def test_replies_between_machines_stop_at_the_hop_limit(self):
        self.meet()
        limits_path = layout.link_root(self.queue) / "config.yaml"
        limits_path.parent.mkdir(parents=True, exist_ok=True)
        limits_path.write_text("limits:\n  hop: 1\n", encoding="utf-8")
        first, _ = self.relay()
        self.sync()
        [arrived] = link.all_messages(self.queue)
        self.assertEqual(self.reins(self.secretary, "reply", arrived["id"], "-m", "hop one")[0], 0)
        self.sync()
        [answer] = link.all_sent(self.queue)
        # The other machine answers again: hop 2, past the limit, so it is refused here and a person is told.
        self.relay(in_reply_to=answer["id"], thread=answer["thread"], hop=2, body="hop two")
        self.sync()
        self.assertEqual([m["body"] for m in link.all_messages(self.queue)], ["please check run 7"])
        self.assertTrue(any("limit" in str(a.get("reason")) for a in link.alerts(self.queue)))

    def test_a_room_gets_at_most_its_messages_a_minute(self):
        self.meet()
        self.addCleanup(setattr, bridge_sync, "ROOM_PER_MINUTE", bridge_sync.ROOM_PER_MINUTE)
        bridge_sync.ROOM_PER_MINUTE = len(bridge_sync._room_sends.get(f"{BOT}:{ROOM}", [])) + 1  # room for one more
        for text in ("one", "two"):
            self.assertEqual(self.reins(self.secretary, "send", "planner@gpu2", "-m", text)[0], 0)
        self.sync()
        relayed = [chat.parse_relay(sent["text"]) for sent in self.fake.sent if sent.get("text", "").startswith("/m@gpu2")]
        self.assertEqual([item["body"] for item in relayed if item], ["one"])
        self.assertEqual(len(link.spool_files(link.outbox(self.queue, "sec"))), 1)  # waits for the next minute

    def test_a_long_message_goes_as_a_file_and_is_read_back(self):
        self.meet()
        body = "x" * 5000
        code, _, err = self.reins(self.secretary, "send", "planner@gpu2", "-m", body)
        self.assertEqual(code, 0, err)
        self.sync()
        document = self.fake.sent[-1]
        self.assertEqual(document["method"], "sendDocument")
        self.assertTrue(document["caption"].startswith(f"/m@{OTHER_NAME}\n"))
        text = document["multipart"].split(b'filename="reins-relay.txt"', 1)[1].split(b"\r\n\r\n", 1)[1]
        self.assertEqual(chat.parse_relay(text.rsplit(b"\r\n--", 1)[0].decode())["body"], body)

    def test_a_pairing_down_for_a_minute_sends_through_the_room(self):
        self.meet()
        link.save_peer(self.queue, {"schema": "reins.peer/1", "alias": "hub", "node": OTHER_NODE, "state": "active",
                                    "pair": "p-" + "1" * 32, "key": "00" * 32, "protocol": 1, "features": []})
        code, out, err = self.reins(self.secretary, "send", "planner@hub", "--json", "-m", "via the pairing")
        self.assertEqual(code, 0, err)
        first = json.loads(out)["id"]
        self.assertTrue((link.outbox(self.queue, "hub") / f"{first}.json").exists())
        link.save_status(self.queue, "hub", {"send_since": "2000-01-01T00:00:00.000Z", "send_error": "down"})
        messages.maintain(self.queue, now=time.time())
        self.assertFalse((link.outbox(self.queue, "hub") / f"{first}.json").exists())
        code, out, err = self.reins(self.secretary, "send", "planner@hub", "--json", "-m", "via the room")
        self.assertEqual(code, 0, err)
        self.sync()
        bodies = [chat.parse_relay(sent["text"])["body"] for sent in self.fake.sent if sent.get("text", "").startswith("/m@gpu2")
                  and chat.parse_relay(sent["text"])]
        self.assertEqual(bodies, ["via the pairing", "via the room"])


    def test_a_topic_another_machine_was_given_stops_being_unassigned_here(self):
        self.meet()
        self.fake.update(message={"message_id": 88, "chat": {"id": ROOM, "type": "supergroup"}, "from": {"id": USER},
                                  "message_thread_id": 88, "forum_topic_created": {"name": "Finance"}})
        self.sync()
        self.assertTrue(link.load_rooms(self.queue, "sec")["topics"][f"{ROOM}:88"]["unassigned"])
        # The other machine's secretary gave it to one of its sessions, and its bot says so in the topic.
        self.fake.room_message("This topic now belongs to reviewer on gpu2.", room=ROOM, topic=88, user=OTHER_BOT,
                               bot=True, username=OTHER_NAME)
        self.sync()
        topic = link.load_rooms(self.queue, "sec")["topics"][f"{ROOM}:88"]
        self.assertEqual((topic["elsewhere"], bool(topic.get("unassigned"))), (str(OTHER_BOT), False))

    def test_another_secretary_answering_in_an_unassigned_topic_does_not_take_it(self):
        self.meet()
        self.fake.update(message={"message_id": 88, "chat": {"id": ROOM, "type": "supergroup"}, "from": {"id": USER},
                                  "message_thread_id": 88, "forum_topic_created": {"name": "Finance"}})
        self.fake.room_message("Which session should have this topic?", room=ROOM, topic=88, user=OTHER_BOT,
                               bot=True, username=OTHER_NAME)
        self.sync()
        topic = link.load_rooms(self.queue, "sec")["topics"][f"{ROOM}:88"]
        self.assertTrue(topic["unassigned"])
        self.assertNotIn("elsewhere", topic)


class TopicTests(RoomTestCase):
    def setUp(self):
        super().setUp()
        self.join(forum=True, admin=True)

    def test_a_session_gets_its_own_topic_and_the_person_answers_there(self):
        code, _, err = self.reins(self.reviewer, "send", "me@sec", "-m", "review done")
        self.assertEqual(code, 0, err)
        self.sync()
        created = [sent for sent in self.fake.sent if sent["method"] == "createForumTopic"]
        self.assertEqual([(c["chat_id"], c["name"]) for c in created], [(ROOM, "reviewer")])
        topic = self.fake.next_topic
        announce, report = self.fake.sent[-2:]
        self.assertIn("reviewer", announce["text"])
        self.assertEqual((report["text"], report["message_thread_id"], report["chat_id"]), ("review done", topic, ROOM))
        # A second message uses the same topic.
        self.assertEqual(self.reins(self.reviewer, "send", "me@sec", "-m", "and more")[0], 0)
        self.sync()
        self.assertEqual(len([s for s in self.fake.sent if s["method"] == "createForumTopic"]), 1)
        self.assertEqual(self.fake.sent[-1]["message_thread_id"], topic)
        # What the person writes in the topic reaches that session, and its answer stays in the topic.
        self.fake.room_message("thanks, merge it", room=ROOM, topic=topic)
        self.sync()
        [incoming] = link.all_messages(self.queue)
        self.assertEqual((incoming["to"]["name"], incoming["body"]), ("reviewer", "thanks, merge it"))
        self.assertEqual(self.reins(self.reviewer, "reply", incoming["id"], "-m", "merged")[0], 0)
        self.sync()
        self.assertEqual((self.fake.sent[-1]["message_thread_id"], self.fake.sent[-1]["chat_id"]), (topic, ROOM))

    def test_general_goes_to_the_secretary_and_an_unassigned_topic_is_flagged(self):
        self.fake.room_message("what is everyone doing?", room=ROOM)
        self.fake.update(message={"message_id": 88, "chat": {"id": ROOM, "type": "supergroup"}, "from": {"id": USER},
                                  "message_thread_id": 88, "forum_topic_created": {"name": "Finance"}})
        self.fake.room_message("budget for December", room=ROOM, topic=88)
        self.fake.room_message("in a topic nobody here saw made", room=ROOM, topic=99)
        self.sync()
        general, unassigned = sorted(link.all_messages(self.queue), key=lambda m: m["created_at"])
        self.assertEqual((general["to"]["name"], general["body"]), ("secretary", "what is everyone doing?"))
        self.assertEqual(unassigned["to"]["name"], "secretary")
        self.assertTrue(unassigned["body"].startswith("[Unassigned topic: #Finance (topic 88). To give it to a "
                                                      f"session here: reins bridge assign --topic={ROOM}:88"))
        # The secretary gives it to a session; from then on the topic reaches that session.
        code, out, err = self.reins(self.secretary, "bridge", "assign", f"--topic={ROOM}:88", "reviewer")
        self.assertEqual(code, 0, err)
        self.sync()
        self.assertEqual((self.fake.sent[-1]["message_thread_id"], self.fake.sent[-1]["chat_id"]), (88, ROOM))
        self.assertIn("reviewer", self.fake.sent[-1]["text"])
        self.fake.room_message("approve it", room=ROOM, topic=88)
        self.sync()
        latest = max(link.all_messages(self.queue), key=lambda m: m["created_at"])
        self.assertEqual((latest["to"]["name"], latest["body"]), ("reviewer", "approve it"))
        # Its own messages go there too, without a new topic.
        self.assertEqual(self.reins(self.reviewer, "send", "me@sec", "-m", "approved")[0], 0)
        self.sync()
        self.assertEqual(self.fake.sent[-1]["message_thread_id"], 88)
        self.assertNotIn("createForumTopic", [sent["method"] for sent in self.fake.sent])
        out = self.reins({}, "bridge", "list")[1]
        self.assertIn("topic Finance (88) -> reviewer here", out)

    def test_the_secretary_and_a_shell_still_write_privately(self):
        self.assertEqual(self.reins(self.secretary, "send", "me@sec", "-m", "from the secretary")[0], 0)
        self.sync()
        self.assertEqual(self.fake.sent[-1]["chat_id"], CHAT)

    def test_a_closed_topic_sends_its_session_to_general(self):
        self.assertEqual(self.reins(self.reviewer, "send", "me@sec", "-m", "first")[0], 0)
        self.sync()
        topic = self.fake.next_topic
        self.fake.room_message("", room=ROOM, topic=topic, forum_topic_closed={})
        self.sync()
        self.assertEqual(self.reins(self.reviewer, "send", "me@sec", "-m", "second")[0], 0)
        self.sync()
        self.assertEqual((self.fake.sent[-1]["text"], self.fake.sent[-1].get("message_thread_id")), ("second", None))

    def test_a_topic_telegram_no_longer_has_falls_back_to_general(self):
        self.assertEqual(self.reins(self.reviewer, "send", "me@sec", "-m", "first")[0], 0)
        self.sync()
        self.fake.gone_topics.add(str(self.fake.next_topic))
        self.assertEqual(self.reins(self.reviewer, "send", "me@sec", "-m", "second")[0], 0)
        self.sync()
        self.assertEqual((self.fake.sent[-1]["text"], self.fake.sent[-1].get("message_thread_id")), ("second", None))
        self.assertEqual(self.reins(self.reviewer, "send", "me@sec", "-m", "third")[0], 0)
        self.sync()
        self.assertEqual((self.fake.sent[-1]["text"], self.fake.sent[-1].get("message_thread_id")), ("third", None))


class ReviewFindingTests(RoomTestCase):
    """What a review of the first version found: each case once."""

    def test_service_messages_and_a_private_block_are_not_messages(self):
        self.join()
        mark = len(self.fake.sent)
        self.fake.room_message("", room=ROOM, pinned_message={"message_id": 5}, reply_to=600)
        self.fake.room_message("", room=ROOM, topic=71, forum_topic_edited={"name": "renamed"})
        self.fake.update(my_chat_member={"chat": {"id": CHAT, "type": "private"}, "from": {"id": USER},
                                         "new_chat_member": {"status": "member", "user": {"id": 42}}})
        self.sync()
        self.assertEqual(self.sent_since(mark), [])
        self.assertEqual(link.all_messages(self.queue), [])
        self.assertEqual(list(link.load_rooms(self.queue, "sec")["rooms"]), [str(ROOM)])

    def test_a_group_the_bot_cannot_write_in_does_not_hold_up_the_private_chat(self):
        self.join()
        self.fake.error["sendMessage"] = (403, "Forbidden: bot is not a member of the supergroup chat")
        self.fake.room_message("", room=ROOM, new_chat_members=[{"id": OTHER_BOT, "is_bot": True,
                                                                  "username": OTHER_NAME}])
        self.fake.push("still reaches you")
        self.sync()
        del self.fake.error["sendMessage"]
        self.assertEqual([m["body"] for m in link.all_messages(self.queue)], ["still reaches you"])
        self.assertTrue(any("cannot write in the group" in str(a.get("reason")) for a in link.alerts(self.queue)))

    def test_a_bot_keeps_its_machine_and_a_strangers_bot_is_not_met(self):
        self.join()
        self.fake.room_message(chat.hello_text("/m@reins_test_bot", OTHER_NODE, "gpu2", time.time()), room=ROOM,
                               user=OTHER_BOT, bot=True, username=OTHER_NAME)
        self.fake.room_message(chat.hello_text("/m@reins_test_bot", "n-" + "c" * 32, "gpu3", time.time()), room=ROOM,
                               user=OTHER_BOT, bot=True, username=OTHER_NAME)
        self.fake.room_message("", room=ROOM, user=5555, new_chat_members=[{"id": 88, "is_bot": True,
                                                                             "username": "rogue_bot"}])
        self.fake.room_message(chat.hello_text("/m@reins_test_bot", "n-" + "d" * 32, "rogue", time.time()), room=ROOM,
                               user=88, bot=True, username="rogue_bot")
        self.sync()
        machines = link.load_rooms(self.queue, "sec")["machines"]
        self.assertEqual({key: value["name"] for key, value in machines.items()}, {str(OTHER_BOT): "gpu2"})
        # A bot that leaves is forgotten.
        self.fake.room_message("", room=ROOM, left_chat_member={"id": OTHER_BOT, "is_bot": True})
        self.sync()
        self.assertEqual(link.load_rooms(self.queue, "sec")["machines"], {})

    def test_the_mark_waits_for_the_session_and_skips_what_never_reached_it(self):
        self.fake.push("this one fails")
        self.sync()
        [message] = link.all_messages(self.queue)
        callback = message["local"]["callback"]
        queue_store.move_request(layout.request_path(self.queue, "pending", callback), self.queue / "failed")
        messages.report(self.queue, now=time.time() + 10)
        self.sync()
        self.assertNotIn("setMessageReaction", [sent["method"] for sent in self.fake.sent])
        self.assertEqual(link.load_message(self.queue, message["id"])["local"]["mark"], "done")

    def test_a_forum_where_the_bot_is_no_admin_or_cannot_make_topics_still_reaches_the_person(self):
        self.join(forum=True, admin=False)
        self.assertEqual(self.reins(self.reviewer, "send", "me@sec", "-m", "not an admin")[0], 0)
        self.sync()
        self.assertEqual((self.fake.sent[-1]["chat_id"], self.fake.sent[-1]["text"]), (CHAT, "not an admin"))
        self.join(forum=True, admin=True)
        self.fake.error["createForumTopic"] = (400, "Bad Request: not enough rights to create a topic")
        self.assertEqual(self.reins(self.reviewer, "send", "me@sec", "-m", "no rights")[0], 0)
        self.sync()
        self.assertEqual((self.fake.sent[-1]["chat_id"], self.fake.sent[-1]["text"]), (CHAT, "no rights"))
        self.assertTrue(any("wrote privately instead" in str(a.get("reason")) for a in link.alerts(self.queue)))

    def test_topics_turned_on_after_the_bot_joined_are_noticed(self):
        self.join(forum=False, admin=True)
        self.fake.room_message("hello", room=ROOM, chat={"id": ROOM, "type": "supergroup", "is_forum": True})
        self.sync()
        self.assertTrue(link.load_rooms(self.queue, "sec")["rooms"][str(ROOM)]["forum"])

    def test_a_topic_reopened_is_its_sessions_again(self):
        self.join(forum=True, admin=True)
        self.assertEqual(self.reins(self.reviewer, "send", "me@sec", "-m", "first")[0], 0)
        self.sync()
        topic = self.fake.next_topic
        self.fake.room_message("", room=ROOM, topic=topic, forum_topic_closed={})
        self.fake.room_message("", room=ROOM, topic=topic, forum_topic_reopened={})
        self.sync()
        self.assertEqual(self.reins(self.reviewer, "send", "me@sec", "-m", "back")[0], 0)
        self.sync()
        self.assertEqual(self.fake.sent[-1]["message_thread_id"], topic)
