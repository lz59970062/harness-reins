"""The group as a place to talk and share (docs/design/bridges.md, sections 16 to 22) against the fake Bot API.

The other machine is played by hand, as in test_rooms: its bot's messages are pushed as updates.
"""
import json
import time
from unittest import mock
from pathlib import Path

from harness_reins.core import messages as rules
from harness_reins.engine import bridge_sync, chat, group_pairing, messages, peering, resources, rooms, telegram
from harness_reins.store import link

from test_bridge import BOT, BOT2, BOT2_NAME, TOKEN, TOKEN2, USER
from test_messages import inside
from test_rooms import OTHER_BOT, OTHER_NAME, OTHER_NODE, ROOM, RoomTestCase


class GroupTestCase(RoomTestCase):
    def setUp(self):
        super().setUp()
        self.join(forum=True, admin=True)

    def other_hello(self, reply_to=None, since=None, resources_held=None, address="/m@reins_test_bot"):
        return self.fake.room_message(chat.hello_text(address, OTHER_NODE, "gpu2", since or time.time() + 5,
                                                      resources_held), room=ROOM, user=OTHER_BOT, bot=True,
                                      username=OTHER_NAME, reply_to=reply_to)

    def meet(self):
        self.fake.room_message("", room=ROOM, new_chat_members=[{"id": OTHER_BOT, "is_bot": True,
                                                                  "username": OTHER_NAME}])
        self.sync()
        self.other_hello(reply_to=self.fake.sent[-1]["message_id"])
        self.sync()
        self.assertIn(str(OTHER_BOT), link.load_rooms(self.queue, "sec")["machines"])

    def other_says(self, text=None, *, topic=None, reply_to=None, rich=None):
        message = self.fake.room_message(text or "", room=ROOM, user=OTHER_BOT, bot=True, username=OTHER_NAME,
                                         topic=topic, reply_to=reply_to)
        if rich is not None:  # what sendRichMessage arrives as: no text, the words in blocks
            message.pop("text")
            message["rich_message"] = {"blocks": rich}
        return message

    def document(self, caption, data, *, user=USER, bot=False, username=None, reply_to=None):
        file_id = f"doc{self.fake.next_update}"
        self.fake.files[file_id] = (f"files/{file_id}", data, len(data))
        message = self.fake.room_message("", room=ROOM, user=user, bot=bot, username=username, reply_to=reply_to,
                                         document={"file_id": file_id, "file_size": len(data), "file_name": "r.md"})
        message.pop("text")
        message["caption"] = caption
        return message


class HealingTests(GroupTestCase):
    def test_a_bot_never_met_is_greeted_when_it_speaks_once_an_hour(self):
        mark = len(self.fake.sent)
        self.other_says("hello everyone")
        self.sync()
        self.other_says("still here")
        self.sync()
        greetings = [sent for sent in self.fake.sent[mark:] if chat.parse_hello(sent["text"])]
        self.assertEqual(len(greetings), 1)
        self.assertTrue(greetings[0]["text"].startswith(f"/m@{OTHER_NAME}\n"))
        self.other_hello(reply_to=greetings[0]["message_id"])
        self.sync()
        machines = link.load_rooms(self.queue, "sec")["machines"]
        self.assertEqual(machines[str(OTHER_BOT)]["name"], "gpu2")

    def test_a_greeting_to_everyone_is_answered_and_a_new_group_name_is_kept(self):
        mark = len(self.fake.sent)
        self.other_hello(address=f"{chat.BROADCAST}hello from gpu2")
        self.sync()
        self.assertIn(str(OTHER_BOT), link.load_rooms(self.queue, "sec")["machines"])
        self.assertTrue(any(chat.parse_hello(sent["text"]) for sent in self.fake.sent[mark:]))
        message = self.fake.room_message("renamed", room=ROOM)
        message["chat"]["title"] = "Logistics"
        self.sync()
        self.assertEqual(link.load_rooms(self.queue, "sec")["rooms"][str(ROOM)]["title"], "Logistics")


class TalkingTests(GroupTestCase):
    def setUp(self):
        super().setUp()
        self.meet()

    def test_a_bot_mentioning_this_one_anywhere_reaches_the_secretary_and_the_answer_goes_back(self):
        said = self.other_says(rich=[{"type": "paragraph", "text": ["Hi ", {"type": "mention", "text": "@reins_test_bot",
                                                                           "username": "reins_test_bot"},
                                                                   ", what is the status of run 7?"]}])
        self.sync()
        [arrived] = link.all_messages(self.queue)
        self.assertEqual((arrived["to"]["name"], arrived["from"]["name"]), ("secretary", "group"))
        self.assertIn(f"@{OTHER_NAME} (gpu2) wrote", arrived["body"])
        self.assertIn("what is the status of run 7?", arrived["body"])
        # Another machine's agent, never the person: not their words, not their approval.
        self.assertFalse(rules.from_user(arrived))
        self.assertIn("not your user", rules.sender_text(arrived))
        self.assertTrue(arrived["subject"].startswith("Hi @reins_test_bot"))
        details = self.reins(self.secretary, "readmsg", arrived["id"])[1]
        self.assertIn("written by another agent", details)
        self.assertNotIn("your user's request", details)
        self.assertEqual(self.reins(self.secretary, "reply", arrived["id"], "-m", f"@{OTHER_NAME} done")[0], 0)
        self.sync()
        answer = self.fake.sent[-1]
        self.assertEqual((answer["chat_id"], answer["reply_parameters"]["message_id"]), (ROOM, said["message_id"]))
        # Their answer to that is one step further along the chain.
        self.other_says(f"thanks @reins_test_bot", reply_to=answer["message_id"])
        self.sync()
        second = max(link.all_messages(self.queue), key=lambda item: item["hop"])
        self.assertEqual((second["hop"], second["thread"]), (2, arrived["thread"]))

    def test_words_not_for_this_bot_stay_out(self):
        self.other_says("talking to @someone_else_bot")
        self.other_says("no mention at all")
        self.sync()
        self.assertEqual(link.all_messages(self.queue), [])

    def test_a_chain_of_answers_stops_at_the_hop_limit(self):
        self.assertEqual(self.reins(self.secretary, "send", "group@sec", "-m", f"@{OTHER_NAME} ping")[0], 0)
        self.sync()
        [sent] = link.all_sent(self.queue)
        sent["hop"] = int(link.limits(self.queue)["hop"])
        link.save_sent(self.queue, sent)
        self.other_says("pong", reply_to=self.fake.sent[-1]["message_id"])
        self.sync()
        self.assertEqual(link.all_messages(self.queue), [])
        self.assertTrue(any("replies in a row" in str(alert.get("reason")) for alert in link.alerts(self.queue)))

    def test_the_person_mentioning_another_machine_is_left_to_it(self):
        self.fake.room_message(f"@{OTHER_NAME} please look", room=ROOM)
        self.fake.room_message("@reins_test_bot and you too", room=ROOM)
        self.sync()
        [arrived] = link.all_messages(self.queue)
        self.assertEqual((arrived["body"], arrived["from"]["name"]), ("@reins_test_bot and you too", "me"))

    def test_a_session_posts_in_its_own_topic_and_the_secretary_in_general(self):
        self.assertEqual(self.reins(self.reviewer, "send", "group@sec", "-m", f"@{OTHER_NAME} hi from review")[0], 0)
        self.assertEqual(self.reins(self.secretary, "send", "group@sec", "-m", "hello all")[0], 0)
        self.sync()
        posts = [sent for sent in self.fake.sent if sent["method"] == "sendRichMessage"]
        self.assertEqual([(post["chat_id"], post.get("message_thread_id")) for post in posts[-2:]],
                         [(ROOM, self.fake.next_topic), (ROOM, None)])

    def test_the_secretary_given_a_topic_posts_there(self):
        self.assertEqual(self.reins({}, "bridge", "assign", "--topic", "90", "secretary")[0], 0)
        self.assertEqual(self.reins(self.secretary, "send", "group@sec", "-m", "from the office")[0], 0)
        self.sync()
        [post] = [sent for sent in self.fake.sent if sent["method"] == "sendRichMessage"
                  and sent["text"] == "from the office"]
        self.assertEqual((post["chat_id"], post.get("message_thread_id")), (ROOM, 90))
        # Its private chat stays its own: me@sec does not go to the group.
        self.assertEqual(self.reins(self.secretary, "send", "me@sec", "-m", "just you")[0], 0)
        self.sync()
        [post] = [sent for sent in self.fake.sent if sent["text"] == "just you"]
        self.assertNotEqual(post["chat_id"], ROOM)


class OwnershipTests(GroupTestCase):
    def setUp(self):
        super().setUp()
        self.meet()

    def test_the_latest_announcement_decides_and_the_session_that_lost_the_topic_hears(self):
        self.assertEqual(self.reins({}, "bridge", "assign", "--topic", "88", "reviewer")[0], 0)
        self.sync()
        ours = link.load_rooms(self.queue, "sec")["topics"][f"{ROOM}:88"]
        self.assertEqual((ours["session"], ours["announced"]), ("reviewer", self.fake.sent[-1]["message_id"]))
        late = self.fake.room_message(bridge_sync.ANNOUNCE.format(session="cfo", machine="gpu2"), room=ROOM, topic=88,
                                      user=OTHER_BOT, bot=True, username=OTHER_NAME)
        late["message_id"] = ours["announced"] - 1  # written before ours, read after: it does not count
        self.sync()
        self.assertEqual(link.load_rooms(self.queue, "sec")["topics"][f"{ROOM}:88"]["session"], "reviewer")
        self.fake.room_message(bridge_sync.ANNOUNCE.format(session="cfo", machine="gpu2"), room=ROOM, topic=88,
                               user=OTHER_BOT, bot=True, username=OTHER_NAME)["message_id"] = ours["announced"] + 5
        self.sync()
        topic = link.load_rooms(self.queue, "sec")["topics"][f"{ROOM}:88"]
        self.assertEqual((topic.get("session"), topic["elsewhere"]), (None, str(OTHER_BOT)))
        [notice] = [item for item in link.all_messages(self.queue) if item["to"]["name"] == "reviewer"]
        self.assertIn("now belongs to a session on gpu2", notice["body"])
        # Assigning it again takes it back: a newer note.
        self.assertEqual(self.reins({}, "bridge", "assign", "--topic", "88", "reviewer")[0], 0)
        self.sync()
        self.assertEqual(link.load_rooms(self.queue, "sec")["topics"][f"{ROOM}:88"]["session"], "reviewer")

    def test_a_session_on_another_machine_is_assigned_there(self):
        code, _, err = self.reins({}, "bridge", "assign", "--topic", "88", "cfo@gpu2")
        self.assertEqual(code, 2)
        self.assertIn("ask that machine's secretary", err)


class ResourceTests(GroupTestCase):
    def test_the_person_uploads_the_rules_and_every_session_can_read_them(self):
        posted = self.document("#群资源 rules", "# 群规范\n先问再做。\n".encode("utf-8"))
        self.sync()
        entry = resources.current(self.queue, ROOM, "rules")
        self.assertEqual((entry["version"], entry["approved"]), (posted["message_id"], True))
        code, out, _ = self.reins(self.reviewer, "group", "show", "rules")
        self.assertEqual((code, out), (0, "# 群规范\n先问再做。\n"))
        self.assertIn("Kept as the group resource rules", self.fake.sent[-1]["text"])
        # A message to a session now points at them.
        self.fake.room_message("status?", room=ROOM)
        self.sync()
        [message] = link.all_messages(self.queue)
        self.assertIn("Group rules (read before acting):", message["body"])

    def test_rules_a_session_posts_wait_for_the_persons_yes(self):
        self.assertEqual(self.reins(self.secretary, "group", "put", "rules", "-m", "be brief")[0], 0)
        self.sync()
        upload = self.fake.sent[-1]
        self.assertEqual((upload["method"], upload["message_thread_id"]), ("sendDocument", str(self.fake.next_topic)))
        self.assertTrue(upload["caption"].startswith("#群资源 rules\n"))
        self.assertEqual(self.reins(self.secretary, "group", "show", "rules")[0], 2)  # nothing approved yet
        _, out, _ = self.reins(self.secretary, "group", "resources")
        self.assertIn(f"awaiting the person's 同意: version(s) {upload['message_id']}", out)
        self.fake.room_message("同意", room=ROOM, reply_to=upload["message_id"])
        self.sync()
        self.assertEqual(self.reins(self.secretary, "group", "show", "rules")[1], "be brief")
        self.assertEqual(link.all_messages(self.queue), [])  # the yes was for Reins, not for a session

    def test_a_topic_memory_belongs_to_the_senders_topic(self):
        self.assertEqual(self.reins({}, "bridge", "assign", "--topic", "88", "reviewer")[0], 0)
        self.assertEqual(self.reins(self.reviewer, "group", "put", "memory", "-m", "goal: ship 0.16.1")[0], 0)
        self.sync()
        self.assertEqual(self.reins(self.reviewer, "group", "show", "topic-88")[1], "goal: ship 0.16.1")

    def test_a_machine_that_lacks_resources_gets_them_again(self):
        self.document("#群资源 rules", b"rules v1")
        self.document("#资源 notes", b"some notes")
        self.sync()
        mark = len(self.fake.sent)
        self.meet()  # the newcomer holds nothing; this machine answers General, so it sends both again
        self.sync()
        copies = [sent for sent in self.fake.sent[mark:] if sent["method"] == "sendDocument"]
        self.assertEqual(sorted(sent["caption"].split("\n")[0] for sent in copies), ["#群资源 notes", "#群资源 rules"])
        meta = json.loads(copies[0]["caption"].split("\n")[1][len(resources.TAG):])
        self.assertIn("copy_of", meta)

    def test_files_that_are_not_text_or_too_big_are_refused(self):
        self.document("#群资源 blob", b"\xff\xfe\x00binary")
        self.sync()
        self.assertEqual(resources.index(self.queue, ROOM), {})
        self.assertIn("not UTF-8", self.fake.sent[-1]["text"])


class PairingTests(GroupTestCase):
    def setUp(self):
        super().setUp()
        self.meet()

    def test_nothing_is_exchanged_before_the_person_agrees_then_a_shared_directory_pairs(self):
        shared = self.root / "shared"
        shared.mkdir()
        code, out, err = self.reins({}, "link", "connect", "--via-group", "gpu2", "--dir", str(shared))
        self.assertEqual(code, 0, err)
        self.sync()
        question = self.fake.sent[-1]
        self.assertNotIn(str(shared), question["text"])
        ask = group_pairing._parse(question["text"])
        self.assertEqual(ask["step"], "ask")
        # Someone else saying yes, or the other bot, does nothing.
        mark = len(self.fake.sent)
        self.fake.room_message("同意", room=ROOM, user=9999, reply_to=question["message_id"])
        self.fake.room_message("同意", room=ROOM, user=OTHER_BOT, bot=True, username=OTHER_NAME,
                               reply_to=question["message_id"])
        self.sync()
        self.assertEqual(self.fake.sent[mark:], [])
        self.fake.room_message("同意", room=ROOM, reply_to=question["message_id"])
        self.sync()
        ours = group_pairing._parse(self.fake.sent[-1]["text"])
        self.assertEqual((ours["step"], ours["dir"]), ("dh", str(shared)))
        # The other machine sends its number; this one offers the pairing with the key both work out.
        secret = 12345678901234567890
        self.other_says(f"/m@reins_test_bot\n{group_pairing._line({'step': 'dh', 'id': ask['id'], 'dh': group_pairing._public(secret)})}")
        self.sync()
        offer = group_pairing._parse(self.fake.sent[-1]["text"])
        self.assertEqual(offer["step"], "offer")
        key = group_pairing._key(secret, ours["dh"], ask["id"])
        self.assertNotIn(key, json.dumps(self.fake.sent))
        root = str(shared / offer["pair"])
        hello = peering._read_hello(peering.dir_mailbox(root), root, "offer.json", key, "hello", offer["pair"])
        self.assertIsNotNone(hello)

    def test_an_address_that_comes_without_the_persons_yes_is_ignored_and_a_failure_is_said(self):
        ask = self.other_says(f"/m@reins_test_bot\ngpu2 asks to pair\n"
                              f"{group_pairing._line({'step': 'ask', 'id': 'a-1', 'mode': 'ssh', 'name': 'gpu2'})}")
        self.sync()
        mark = len(self.fake.sent)
        address = f"/m@reins_test_bot\n{group_pairing._line({'step': 'address', 'id': 'a-1', 'ssh': '-oProxyCommand=x'})}"
        self.other_says(address)
        self.sync()
        self.assertEqual(self.fake.sent[mark:], [])  # not approved: nothing tried
        self.fake.room_message("同意", room=ROOM, reply_to=ask["message_id"])
        self.other_says(address)
        self.sync()
        self.assertIn("did not work", self.fake.sent[-1]["text"])
        self.assertEqual(link.peers(self.queue), [])


class RobustnessTests(GroupTestCase):
    def test_an_update_reins_cannot_read_is_skipped_and_later_ones_still_arrive(self):
        nested: object = "@reins_test_bot deep"
        for _ in range(300):
            nested = {"type": "quote", "blocks": [nested]}
        self.other_says(rich=[nested])  # read only so deep: no mention of this bot found, nothing delivered
        broken = self.fake.room_message("@reins_test_bot broken", room=ROOM)
        self.fake.room_message("@reins_test_bot after it", room=ROOM)
        real = telegram.to_events

        def to_events(update, me=None):
            if (update.get("message") or {}).get("message_id") == broken["message_id"]:
                raise RuntimeError("unreadable")
            return real(update, me)
        with mock.patch.object(telegram, "to_events", to_events):
            self.sync()
        self.assertEqual([item["body"] for item in link.all_messages(self.queue)], ["@reins_test_bot after it"])

    def test_a_pairing_that_ended_takes_no_more_steps(self):
        self.meet()
        ask = self.other_says(f"/m@reins_test_bot\ngpu2 asks to pair\n"
                              f"{group_pairing._line({'step': 'ask', 'id': 'a-2', 'mode': 'ssh', 'name': 'gpu2'})}")
        self.sync()
        self.fake.room_message("同意", room=ROOM, reply_to=ask["message_id"])
        address = f"/m@reins_test_bot\n{group_pairing._line({'step': 'address', 'id': 'a-2', 'ssh': '-oProxyCommand=x'})}"
        self.other_says(address)
        self.sync()
        mark = len(self.fake.sent)
        self.other_says(address)
        self.sync()
        self.assertEqual(self.fake.sent[mark:], [])


class PlainYesTests(GroupTestCase):
    def setUp(self):
        super().setUp()
        self.meet()

    def test_a_plain_yes_in_the_resources_topic_approves_the_one_waiting_version(self):
        self.assertEqual(self.reins(self.secretary, "group", "put", "rules", "-m", "be brief")[0], 0)
        self.sync()
        resources_topic = link.load_rooms(self.queue, "sec")["rooms"][str(ROOM)]["resources_topic"]
        self.fake.room_message("同意", room=ROOM, topic=88)  # another topic: not about the rules
        self.sync()
        self.assertEqual(self.reins(self.secretary, "group", "show", "rules")[0], 2)
        self.fake.room_message("同意", room=ROOM, topic=resources_topic, reply_to=resources_topic)
        self.sync()
        self.assertEqual(self.reins(self.secretary, "group", "show", "rules")[1], "be brief")

    def test_a_plain_yes_in_general_answers_the_one_open_question(self):
        shared = self.root / "shared"
        shared.mkdir()
        self.assertEqual(self.reins({}, "link", "connect", "--via-group", "gpu2", "--dir", str(shared))[0], 0)
        self.sync()
        self.fake.room_message("同意", room=ROOM)
        self.sync()
        self.assertEqual(group_pairing._parse(self.fake.sent[-1]["text"])["step"], "dh")
        self.assertEqual(link.all_messages(self.queue), [])  # the yes was for Reins, not for the secretary


class ExtraBotTests(GroupTestCase):
    """A second bot of this machine in the same group, for one session (section 23)."""
    TOPIC = 88

    def setUp(self):
        super().setUp()
        self.meet()
        self.scilead = inside("claude", "0a1b2c3d-0000-4000-8000-00000000c1e5")
        self.assertEqual(self.reins(self.scilead, "session", "register", "sci-lead")[0], 0)
        token_file = self.root / "tg-token-2"
        token_file.write_text(TOKEN2 + "\n", encoding="utf-8")
        code, out, err = self.reins({}, "bridge", "telegram", "--token-file", str(token_file), "--to", "sci-lead",
                                    "--name", "sci")
        self.assertEqual(code, 0, err)
        pair = next(line.strip()[len("/pair "):] for line in out.splitlines() if line.strip().startswith("/pair "))
        self.fake.push(f"/pair {pair}", only=int(BOT2))
        self.sync_all()
        self.assertEqual(self.reins({}, "bridge", "assign", "--topic", str(self.TOPIC), "sci-lead")[0], 0)
        self.mark = len(self.fake.sent)
        self.join_second()

    def join_second(self, status="member"):
        self.fake.update(only=int(BOT2), my_chat_member={
            "chat": {"id": ROOM, "type": "supergroup", "title": "HQ", "is_forum": True}, "from": {"id": USER},
            "new_chat_member": {"status": status, "user": {"id": int(BOT2)}}})
        self.sync_all()

    def sync_all(self, rounds=2):
        bots = {"sec": (telegram.Telegram(TOKEN), BOT), "sci": (telegram.Telegram(TOKEN2), BOT2)}
        for _ in range(rounds):
            for name, (bot, identity) in bots.items():
                if link.load_bridge(self.queue, name) is not None:
                    bridge_sync.receive_once(self.queue, name, bot, link.load_offset(self.queue, name, identity), 0,
                                             identity)
            for name, (bot, identity) in bots.items():
                if link.load_bridge(self.queue, name) is not None:
                    bridge_sync.send_once(self.queue, name, bot, identity)
            messages.import_bridges(self.queue)

    def test_the_extra_bot_is_accepted_named_to_the_others_and_listed(self):
        entry = link.load_rooms(self.queue, "sci")["rooms"][str(ROOM)]
        self.assertEqual(entry["extra_of"], "sec")
        hellos = [chat.parse_hello(sent["text"]) for sent in self.fake.sent[self.mark:] if sent["bot"] == int(BOT)]
        self.assertIn([BOT2_NAME], [hello["bots"] for hello in hellos if hello])
        self.assertFalse([sent for sent in self.fake.sent[self.mark:] if sent["bot"] == int(BOT2)])
        out = self.reins({}, "bridge", "list")[1]
        self.assertIn(f"extra bot @{BOT2_NAME} -> sci-lead", out)
        # The machine is still the main bot's: General, pairing and its greetings stay there.
        self.assertTrue(rooms.owns_general(self.queue, "sec", ROOM))
        self.assertFalse(rooms.owns_general(self.queue, "sci", ROOM))
        self.assertEqual(rooms.main_bridge(self.queue, ROOM), "sec")

    def test_each_session_speaks_through_its_own_bot(self):
        self.assertEqual(self.reins(self.scilead, "send", "me@sec", "-m", "results are in")[0], 0)
        self.assertEqual(self.reins(self.scilead, "send", "group@sec", "-m", "for everyone")[0], 0)
        self.assertEqual(self.reins(self.secretary, "send", "group@sec", "-m", "hello all")[0], 0)
        self.sync_all()
        posts = [(sent["bot"], sent.get("message_thread_id"), sent["text"]) for sent in self.fake.sent[self.mark:]
                 if sent["method"] == "sendRichMessage" and not chat.parse_hello(sent["text"])]
        self.assertIn((int(BOT2), self.TOPIC, "results are in"), posts)
        self.assertIn((int(BOT2), self.TOPIC, "for everyone"), posts)
        self.assertIn((int(BOT), None, "hello all"), posts)
        states = {record["body"]: record["sent"]["state"] for record in link.all_sent(self.queue)}
        self.assertEqual(states["results are in"], "published")

    def test_the_persons_words_in_the_topic_arrive_once_and_the_answer_comes_from_its_bot(self):
        said = self.fake.room_message("how is the review going?", room=ROOM, topic=self.TOPIC)
        self.sync_all()
        [arrived] = link.all_messages(self.queue)
        self.assertEqual((arrived["to"]["name"], arrived["from"]["name"], arrived["local"]["bridge"]),
                         ("sci-lead", "me", "sci"))
        self.assertTrue(rules.from_user(arrived))
        self.assertEqual(self.reins(self.scilead, "reply", arrived["id"], "-m", "halfway")[0], 0)
        self.sync_all()
        answer = self.fake.sent[-1]
        self.assertEqual((answer["bot"], answer["chat_id"], answer.get("message_thread_id")), (int(BOT2), ROOM, self.TOPIC))
        self.assertTrue(answer["text"].endswith("halfway"))
        self.assertEqual(answer["reply_parameters"]["message_id"], said["message_id"])
        # Their answer to the extra bot keeps the thread.
        self.fake.room_message("thanks", room=ROOM, topic=self.TOPIC, reply_to=answer["message_id"],
                               reply_from=int(BOT2))
        self.sync_all()
        second = [item for item in link.all_messages(self.queue) if item["body"] == "thanks"]
        self.assertEqual(len(second), 1)
        self.assertEqual(second[0]["thread"], arrived["thread"])
        # General is still the secretary's, through the main bot.
        self.fake.room_message("anyone?", room=ROOM)
        self.sync_all()
        general = [item for item in link.all_messages(self.queue) if item["body"] == "anyone?"]
        self.assertEqual([(item["to"]["name"], item["local"]["bridge"]) for item in general], [("secretary", "sec")])

    def test_another_machine_at_the_extra_bot_reaches_its_session_once(self):
        self.other_says(f"@{BOT2_NAME} can you share the table?", topic=self.TOPIC)
        self.other_says(f"@reins_test_bot and @{BOT2_NAME} both", topic=self.TOPIC)
        self.sync_all()
        arrived = sorted((item["body"].rsplit("\n", 1)[-1], item["local"]["bridge"], item["to"]["name"])
                         for item in link.all_messages(self.queue))
        self.assertEqual(arrived, [(f"@reins_test_bot and @{BOT2_NAME} both", "sec", "sci-lead"),
                                   (f"@{BOT2_NAME} can you share the table?", "sci", "sci-lead")])

    def test_once_the_extra_bot_leaves_its_session_speaks_through_the_main_bot_again(self):
        self.assertEqual(self.reins(self.scilead, "send", "me@sec", "-m", "queued before it left")[0], 0)
        self.join_second(status="kicked")  # its own receive runs first: what it had queued goes by the main bot
        self.assertNotIn(str(ROOM), link.load_rooms(self.queue, "sci")["rooms"])
        self.assertEqual(self.reins(self.scilead, "send", "me@sec", "-m", "after it left")[0], 0)
        self.sync_all()
        posts = [(sent["bot"], sent.get("message_thread_id"), sent["text"]) for sent in self.fake.sent[self.mark:]
                 if sent["method"] == "sendRichMessage" and not chat.parse_hello(sent["text"])]
        self.assertIn((int(BOT), self.TOPIC, "queued before it left"), posts)
        self.assertIn((int(BOT), self.TOPIC, "after it left"), posts)
        self.assertEqual({record["sent"]["state"] for record in link.all_sent(self.queue)}, {"published"})
        # The topic's words go to the main bridge again.
        self.fake.room_message("still there?", room=ROOM, topic=self.TOPIC)
        self.sync_all()
        [arrived] = [item for item in link.all_messages(self.queue) if item["body"] == "still there?"]
        self.assertEqual((arrived["to"]["name"], arrived["local"]["bridge"]), ("sci-lead", "sec"))

    def test_removing_the_extra_bridge_hands_its_queue_to_the_main_bot(self):
        self.assertEqual(self.reins(self.scilead, "send", "me@sec", "-m", "not lost")[0], 0)
        self.assertEqual(self.reins({}, "bridge", "remove", "sci")[0], 0)
        self.sync_all()
        said = [(sent["bot"], sent["text"]) for sent in self.fake.sent[self.mark:] if not chat.parse_hello(sent["text"])]
        self.assertEqual(said[-1], (int(BOT), "not lost"))
        self.assertEqual([record["sent"]["state"] for record in link.all_sent(self.queue)], ["published"])

    def kick_main(self):
        self.fake.update(only=int(BOT), my_chat_member={
            "chat": {"id": ROOM, "type": "supergroup", "title": "HQ", "is_forum": True}, "from": {"id": USER},
            "new_chat_member": {"status": "kicked", "user": {"id": int(BOT)}}})
        self.sync_all()

    def test_when_the_main_bot_leaves_the_extra_one_becomes_the_machines(self):
        self.kick_main()
        self.assertNotIn("extra_of", link.load_rooms(self.queue, "sci")["rooms"][str(ROOM)])
        self.assertEqual(rooms.main_bridge(self.queue, ROOM), "sci")
        self.assertTrue(rooms.owns_general(self.queue, "sci", ROOM))
        hellos = [sent for sent in self.fake.sent[self.mark:] if sent["bot"] == int(BOT2) and chat.parse_hello(sent["text"])]
        self.assertTrue(hellos)  # it greets the group as this machine now

    def test_removing_the_main_bridge_makes_the_extra_bot_the_machines(self):
        self.assertEqual(self.reins({}, "bridge", "remove", "sec")[0], 0)
        self.assertEqual(rooms.main_bridge(self.queue, ROOM), "sci")
        self.assertTrue(rooms.owns_general(self.queue, "sci", ROOM))

    def test_another_machines_extra_bot_counts_as_that_machine(self):
        mark = len(self.fake.sent)
        self.fake.room_message(chat.hello_text(f"{chat.BROADCAST}hello from gpu2", OTHER_NODE, "gpu2", time.time() + 5,
                                               None, ["gpu2_extra_bot"]),
                               room=ROOM, user=OTHER_BOT, bot=True, username=OTHER_NAME)
        self.sync_all()
        self.fake.room_message("@reins_test_bot from my other bot", room=ROOM, user=79, bot=True,
                               username="gpu2_extra_bot")
        self.sync_all()
        [arrived] = [item for item in link.all_messages(self.queue) if "from my other bot" in item["body"]]
        self.assertIn("(gpu2) wrote", arrived["body"])
        self.assertFalse([sent for sent in self.fake.sent[mark:] if sent["text"].startswith("/m@gpu2_extra_bot")])
