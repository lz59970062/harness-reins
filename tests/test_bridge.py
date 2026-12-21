"""Bridges to Telegram (docs/design/bridges.md, group B) against a fake Bot API on this machine.

The fake implements getMe, getWebhookInfo, getUpdates, getFile and the send calls. Each
test drives the poller step by step (bridge_sync.receive_once / send_once) and the
tower's import, so every state between them can be checked.
"""
import json
import os
from pathlib import Path
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from harness_reins.core import messages as rules
from harness_reins.engine import bridge_sync, messages, telegram
from harness_reins.store import layout, link

from test_messages import CLAUDE_SESSION, MessageTestCase, inside

TOKEN = "123456789:AAFakeTokenForReinsTests_abcdefghijk"
BOT = "42"  # the fake getMe id
TOKEN2 = "987654321:AASecondFakeTokenForReinsTests_xyz"  # a second bot of the same machine (section 23)
BOT2, BOT2_NAME = "43", "sci_test_bot"
BOTS = {TOKEN: (42, "reins_test_bot"), TOKEN2: (43, BOT2_NAME)}
CHAT, USER = 1001, 2002


class FakeTelegram:
    def __init__(self):
        self.updates, self.sent, self.calls = [], [], []
        self.files = {}          # file_id -> (path, bytes, size reported by getFile)
        self.error = {}          # method -> (status, description)
        self.webhook = ""
        self.gone_topics = set()  # topics deleted on Telegram's side
        self.forums = set()       # groups with topics turned on
        self.admins = []          # getChatAdministrators: [(id, username, is_bot)]
        self.next_update, self.next_message, self.next_topic = 1, 500, 70
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                prefix = f"/file/bot{TOKEN}/"
                entry = next((data for path, data, _ in fake.files.values() if self.path == prefix + path), None)
                if entry is None:
                    return self.answer(404, {"ok": False})
                self.send_response(200)
                self.send_header("Content-Length", str(len(entry)))
                self.end_headers()
                self.wfile.write(entry)

            def do_POST(self):
                _, bot, method = self.path.split("/", 2)
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.headers.get("Content-Type", "").startswith("multipart/form-data"):
                    body = {"multipart": raw}
                    for name in ("chat_id", "caption", "reply_parameters", "message_thread_id"):
                        marker = f'name="{name}"\r\n\r\n'.encode()
                        if marker in raw:
                            body[name] = raw.split(marker, 1)[1].split(b"\r\n", 1)[0].decode()
                else:
                    body = json.loads(raw or b"{}")
                fake.calls.append((method, body))
                if bot[3:] not in BOTS:
                    return self.answer(401, {"ok": False, "error_code": 401, "description": "Unauthorized"})
                own_id, own_name = BOTS[bot[3:]]
                if method in fake.error:
                    status, text = fake.error[method]
                    return self.answer(status, {"ok": False, "error_code": status, "description": text})
                if method == "getMe":
                    return self.answer(200, {"ok": True, "result": {"id": own_id, "is_bot": True, "username": own_name}})
                if method == "getWebhookInfo":
                    return self.answer(200, {"ok": True, "result": {"url": fake.webhook}})
                if method == "getUpdates":
                    offset = body.get("offset") or 0
                    # An update marked "only" reaches that bot alone (its own chats, its own membership).
                    return self.answer(200, {"ok": True, "result": [
                        {key: value for key, value in u.items() if key != "only"} for u in fake.updates
                        if u["update_id"] >= offset and u.get("only", own_id) == own_id]})
                if method == "getChatAdministrators":
                    return self.answer(200, {"ok": True, "result": [
                        {"status": "administrator", "user": {"id": uid, "username": uname, "is_bot": is_bot}}
                        for uid, uname, is_bot in fake.admins]})
                if method == "getFile":
                    path, _, size = fake.files[body["file_id"]]
                    return self.answer(200, {"ok": True, "result": {"file_path": path, "file_size": size}})
                if str(body.get("message_thread_id")) in fake.gone_topics:
                    return self.answer(400, {"ok": False, "error_code": 400,
                                             "description": "Bad Request: message thread not found"})
                body["bot"] = own_id
                if method == "setMessageReaction":
                    fake.sent.append(dict(body, method=method, text=""))
                    return self.answer(200, {"ok": True, "result": True})
                if method == "createForumTopic":
                    fake.next_topic += 1
                    fake.sent.append(dict(body, method=method, text=""))
                    return self.answer(200, {"ok": True, "result": {"message_thread_id": fake.next_topic,
                                                                    "name": body["name"]}})
                if method in ("sendMessage", "sendRichMessage", "sendPhoto", "sendDocument"):
                    fake.next_message += 1
                    text = (body["rich_message"]["markdown"] if method == "sendRichMessage"
                            else body.get("text", body.get("caption", "")))
                    fake.sent.append(dict(body, method=method, message_id=fake.next_message, text=text))
                    return self.answer(200, {"ok": True, "result": {"message_id": fake.next_message}})
                return self.answer(404, {"ok": False, "error_code": 404, "description": "Not Found"})

            def answer(self, status, payload):
                data = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def push(self, text=None, *, chat=CHAT, user=USER, kind="private", reply_to=None, photo=False, caption=None,
             document=None, data=b"\x89PNG fake image", size=None, sticker=False, only=None):
        message = {"message_id": 900 + self.next_update, "date": int(time.time()),
                   "chat": {"id": chat, "type": kind}, "from": {"id": user, "is_bot": False}}
        if text is not None:
            message["text"] = text
        if photo or document:
            file_id = f"f{self.next_update}"
            self.files[file_id] = (f"files/{file_id}", data, len(data) if size is None else size)
            entry = {"file_id": file_id, "file_size": len(data) if size is None else size}
            if photo:
                message["photo"] = [{"file_id": "small", "file_size": 1}, entry]
            else:
                message["document"] = dict(entry, file_name=document)
        if caption is not None:
            message["caption"] = caption
        if sticker:
            message["sticker"] = {"file_id": "s"}
        if reply_to is not None:
            message["reply_to_message"] = {"message_id": reply_to}
        self.updates.append({"update_id": self.next_update, "message": message,
                             **({"only": only} if only is not None else {})})
        self.next_update += 1
        return message

    def update(self, **fields):
        """Any other update, as Telegram would send it."""
        self.updates.append({"update_id": self.next_update, **fields})
        self.next_update += 1

    def room_message(self, text, *, room, user=USER, bot=False, username=None, topic=None, reply_to=None,
                     reply_from=None, **extra):
        message = {"message_id": 900 + self.next_update, "date": int(time.time()), "text": text,
                   "chat": {"id": room, "type": "supergroup", "is_forum": room in self.forums},
                   "from": {"id": user, "is_bot": bot, "username": username}, **extra}
        if topic is not None:
            message.update(message_thread_id=topic, is_topic_message=True)
            message["reply_to_message"] = {"message_id": topic, "forum_topic_created": {"name": f"topic {topic}"}}
        if reply_to is not None:
            message["reply_to_message"] = {"message_id": reply_to, "from": {"id": reply_from or 42, "is_bot": True}}
        self.update(message=message)
        return message

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class BridgeTestCase(MessageTestCase):
    def setUp(self):
        super().setUp()
        self.fake = FakeTelegram()
        self.addCleanup(self.fake.close)
        os.environ[telegram.API_ENV] = self.fake.url
        self.base[telegram.API_ENV] = self.fake.url
        self.token_file = self.root / "tg-token"
        self.token_file.write_text(TOKEN + "\n", encoding="utf-8")
        self.secretary = inside("claude", CLAUDE_SESSION)
        self.assertEqual(self.reins(self.secretary, "session", "register", "secretary")[0], 0)

    def connect(self, *extra):
        code, out, err = self.reins({}, "bridge", "telegram", "--token-file", str(self.token_file), "--to", "secretary",
                                    "--name", "sec", *extra)
        self.assertEqual(code, 0, err)
        lines = [line for line in out.splitlines() if line.strip().startswith("/pair ")]
        return out, (lines[0].strip()[len("/pair "):] if lines else None)

    def sync(self, rounds=2):
        bot = telegram.Telegram(TOKEN)
        for _ in range(rounds):
            bridge_sync.receive_once(self.queue, "sec", bot, link.load_offset(self.queue, "sec", BOT), 0, BOT)
            bridge_sync.send_once(self.queue, "sec", bot, BOT)
            messages.import_bridges(self.queue)

    def pair(self):
        _, code = self.connect()
        self.fake.push(f"/pair {code}")
        self.sync()
        return code


class PairingTests(BridgeTestCase):
    def test_the_address_is_shown_and_only_the_code_pairs(self):
        out, code = self.connect()
        self.assertIn("you are me@sec", out)
        self.assertIn("@reins_test_bot", out)
        self.fake.push("/pair wrong-code")
        self.fake.push(f"/pair {code}", kind="group")
        self.sync()
        self.assertIsNone(link.load_bridge(self.queue, "sec")["chat"])
        self.fake.push(f"/pair {code}")
        self.sync()
        bridge = link.load_bridge(self.queue, "sec")
        self.assertEqual((bridge["chat"], bridge["user"]), (CHAT, USER))
        self.assertNotIn("pair_hash", bridge)
        self.assertIn("me@sec", self.fake.sent[-1]["text"])
        out, again = self.connect("--wake", "never")  # settings change, no new pairing
        self.assertIsNone(again)
        self.assertEqual(link.load_bridge(self.queue, "sec")["chat"], CHAT)

    def test_a_stranger_is_dropped_unanswered_and_reported(self):
        self.pair()
        answered = len(self.fake.sent)
        self.fake.push("hello", chat=7777, user=8888)
        self.sync()
        self.assertEqual([m for m in link.all_messages(self.queue)], [])
        self.assertEqual(len(self.fake.sent), answered)
        self.assertTrue(any("other than the paired one" in str(a.get("reason")) for a in link.alerts(self.queue)))

    def test_a_bad_token_or_a_webhook_is_explained(self):
        self.token_file.write_text("123456789:AAWrongTokenWrongTokenWrong\n", encoding="utf-8")
        code, _, err = self.reins({}, "bridge", "telegram", "--token-file", str(self.token_file), "--to", "secretary")
        self.assertEqual(code, 2)
        self.assertIn("not valid", err)
        self.token_file.write_text(TOKEN, encoding="utf-8")
        self.fake.webhook = "https://example.invalid/hook"
        code, _, err = self.reins({}, "bridge", "telegram", "--token-file", str(self.token_file), "--to", "secretary")
        self.assertEqual(code, 2)
        self.assertIn("webhook", err)


class MessageFlowTests(BridgeTestCase):
    def setUp(self):
        super().setUp()
        self.pair()

    def test_a_chat_message_reaches_the_session_as_from_its_user(self):
        self.fake.push("summarise today please")
        self.sync()
        [message] = link.all_messages(self.queue)
        self.assertEqual(message["to"]["name"], "secretary")
        self.assertEqual(rules.sender_text(message), "me@sec (Telegram, your user)")
        request = json.loads(layout.request_path(self.queue, "pending", message["local"]["callback"]).read_text())
        self.assertEqual(request["callback_mode"], "cli")  # a closed Claude session is started, as for local messages
        self.assertIn("written by your user in their paired Telegram chat", request["prompt"])
        details = Path(request["prompt_details_path"]).read_text(encoding="utf-8")
        self.assertIn("Treat it as your user's request", details)

    def test_the_session_writes_back_and_a_reply_keeps_the_thread(self):
        code, out, err = self.reins(self.secretary, "send", "me@sec", "--json", "-m", "Daily report: all green")
        self.assertEqual(code, 0, err)
        item = json.loads(out)
        self.sync()
        self.assertEqual(self.fake.sent[-1]["text"], "Daily report: all green")
        self.assertEqual(self.fake.sent[-1]["chat_id"], CHAT)
        self.assertEqual(link.load_sent(self.queue, item["id"])["sent"]["state"], "published")
        bot_message = self.fake.sent[-1]["message_id"]
        user_message = self.fake.push("why is GPU 3 idle?", reply_to=bot_message)
        self.sync()
        [incoming] = link.all_messages(self.queue)
        self.assertEqual((incoming["thread"], incoming["in_reply_to"], incoming["hop"]), (item["thread"], item["id"], 0))
        code, _, err = self.reins(self.secretary, "reply", incoming["id"], "-m", "it finished early")
        self.assertEqual(code, 0, err)
        self.sync()
        self.assertEqual(self.fake.sent[-1]["text"], "Re: why is GPU 3 idle?\n\nit finished early")
        self.assertEqual(self.fake.sent[-1]["reply_parameters"]["message_id"], user_message["message_id"])

    def test_a_long_report_goes_in_parts_in_order(self):
        text = "\n".join(f"line {n} " + "x" * 60 for n in range(600))  # about 42 000 characters
        self.assertEqual(self.reins(self.secretary, "send", "me@sec", "-m", text)[0], 0)
        self.sync()
        parts = [sent for sent in self.fake.sent if "line" in sent["text"][:10]]
        self.assertEqual([sent["method"] for sent in parts], ["sendRichMessage", "sendRichMessage"])
        self.assertTrue(all(len(part["text"]) <= telegram.RICH_LIMIT for part in parts))
        self.assertEqual("\n".join(part["text"] for part in parts).replace("\n\n", "\n"), text)

    def test_markdown_from_the_session_is_sent_to_be_rendered(self):
        report = "## Run 7\n\n| GPU | util |\n|---|---|\n| 0 | 98% |\n\n- loss `0.31`"
        code, out, err = self.reins(self.secretary, "send", "me@sec", "--json", "-m", report)
        self.assertEqual(code, 0, err)
        self.sync()
        sent = self.fake.sent[-1]
        self.assertEqual((sent["method"], sent["rich_message"], sent["chat_id"]),
                         ("sendRichMessage", {"markdown": report}, CHAT))
        self.assertEqual(link.load_sent(self.queue, json.loads(out)["id"])["sent"]["state"], "published")
        # A reply keeps its thread as a rich message too.
        user_message = self.fake.push("and GPU 3?", reply_to=sent["message_id"])
        self.sync()
        [incoming] = link.all_messages(self.queue)
        self.assertEqual(self.reins(self.secretary, "reply", incoming["id"], "-m", "**idle**")[0], 0)
        self.sync()
        self.assertEqual(self.fake.sent[-1]["method"], "sendRichMessage")
        self.assertEqual(self.fake.sent[-1]["reply_parameters"]["message_id"], user_message["message_id"])

    def test_markdown_telegram_will_not_render_still_arrives_as_plain_text(self):
        self.fake.error["sendRichMessage"] = (400, "Bad Request: can't parse rich message")
        code, out, err = self.reins(self.secretary, "send", "me@sec", "--json", "-m", "![chart](plots/loss.png)")
        self.assertEqual(code, 0, err)
        self.sync()
        self.assertEqual((self.fake.sent[-1]["method"], self.fake.sent[-1]["text"]),
                         ("sendMessage", "![chart](plots/loss.png)"))
        self.assertEqual(link.load_sent(self.queue, json.loads(out)["id"])["sent"]["state"], "published")
        # A failure that is not about the text is retried as before, never sent plain in its place.
        self.fake.error["sendRichMessage"] = (500, "Internal Server Error")
        self.assertEqual(self.reins(self.secretary, "send", "me@sec", "-m", "later")[0], 0)
        with self.assertRaises(telegram.TelegramError):
            bridge_sync.send_once(self.queue, "sec", telegram.Telegram(TOKEN), BOT)
        self.assertNotIn("later", [sent["text"] for sent in self.fake.sent])
        del self.fake.error["sendRichMessage"]
        self.sync()
        self.assertEqual((self.fake.sent[-1]["method"], self.fake.sent[-1]["text"]), ("sendRichMessage", "later"))

    def test_a_repeated_update_makes_one_message(self):
        self.fake.push("once only")
        bot = telegram.Telegram(TOKEN)
        for _ in range(2):  # as if the poller died before saving the offset
            bridge_sync.receive_once(self.queue, "sec", bot, None, 0, BOT)
            messages.import_bridges(self.queue)
        self.assertEqual([m["body"] for m in link.all_messages(self.queue)], ["once only"])

    def test_a_kind_not_passed_on_gets_a_short_answer(self):
        self.fake.push(sticker=True)
        self.sync()
        self.assertEqual(link.all_messages(self.queue), [])
        self.assertEqual(self.fake.sent[-1]["text"], bridge_sync.UNSUPPORTED)

    def test_a_photo_and_a_file_arrive_as_paths_the_session_can_read(self):
        self.fake.push(photo=True, data=b"\x89PNG the chart")
        self.fake.push(document="../../notes .md", caption="read this", data=b"# notes")
        self.sync()
        photo, document = sorted(link.all_messages(self.queue), key=lambda m: m["created_at"])
        self.assertEqual(photo["body"], "[photo: photo.jpg]")
        self.assertEqual(Path(photo["refs"][0]["path"]).read_bytes(), b"\x89PNG the chart")
        self.assertEqual(document["body"], "read this")
        saved = Path(document["refs"][0]["path"])
        self.assertEqual(saved.read_bytes(), b"# notes")
        self.assertTrue(saved.resolve().is_relative_to(link.attachments_dir(self.queue, "sec").resolve()))
        self.assertEqual(saved.name, "notes .md")
        if os.name != "nt":
            self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        details = Path(json.loads(layout.request_path(self.queue, "pending", document["local"]["callback"])
                                  .read_text())["prompt_details_path"]).read_text(encoding="utf-8")
        self.assertIn(f"Reference: path {saved}", details)
        self.assertIn("files your user sent", details)

    def test_a_file_over_the_bot_limit_is_answered_not_fetched(self):
        self.fake.push(document="big.zip", size=telegram.DOWNLOAD_LIMIT + 1)
        self.sync()
        self.assertEqual(link.all_messages(self.queue), [])
        self.assertEqual(self.fake.sent[-1]["text"], bridge_sync.TOO_BIG)

    def test_the_session_sends_photos_and_files(self):
        image, notes = self.root / "loss.png", self.root / "run.log"
        image.write_bytes(b"\x89PNG loss curve")
        notes.write_text("epoch 1\n", encoding="utf-8")
        code, out, err = self.reins(self.secretary, "send", "me@sec", "--json", "-m", "today's curve",
                                    "--attach", str(image), "--attach", str(notes))
        self.assertEqual(code, 0, err)
        item = json.loads(out)
        image.write_bytes(b"changed later")  # what goes out is what was named at send time
        self.sync()
        photo, document = self.fake.sent[-2:]
        self.assertEqual((photo["method"], photo["caption"]), ("sendPhoto", "today's curve"))
        self.assertIn(b"\x89PNG loss curve", photo["multipart"])
        self.assertEqual(document["method"], "sendDocument")
        self.assertNotIn("caption", document)
        self.assertEqual(link.load_sent(self.queue, item["id"])["sent"]["state"], "published")

    def test_a_long_text_goes_before_the_files(self):
        image = self.root / "a.png"
        image.write_bytes(b"\x89PNG")
        self.assertEqual(self.reins(self.secretary, "send", "me@sec", "-m", "x" * 2000, "--attach", str(image))[0], 0)
        self.sync()
        text, photo = self.fake.sent[-2:]
        self.assertEqual((text["method"], len(text["text"])), ("sendRichMessage", 2000))
        self.assertNotIn("caption", photo)

    def test_a_retry_after_a_failure_halfway_sends_only_the_rest(self):
        image, notes = self.root / "a.png", self.root / "b.log"
        image.write_bytes(b"\x89PNG")
        notes.write_text("log\n", encoding="utf-8")
        code, out, err = self.reins(self.secretary, "send", "me@sec", "--json", "-m", "both",
                                    "--attach", str(image), "--attach", str(notes))
        self.assertEqual(code, 0, err)
        item = json.loads(out)
        self.fake.error["sendDocument"] = (500, "Internal Server Error")
        bot = telegram.Telegram(TOKEN)
        with self.assertRaises(telegram.TelegramError):
            bridge_sync.send_once(self.queue, "sec", bot, BOT)
        del self.fake.error["sendDocument"]
        self.sync()
        uploads = [entry["method"] for entry in self.fake.sent if entry["method"] not in ("sendMessage", "sendRichMessage")]
        self.assertEqual(uploads, ["sendPhoto", "sendDocument"])  # the photo that went is not sent again
        sent = link.load_sent(self.queue, item["id"])["sent"]
        self.assertEqual(sent["state"], "published")

    def test_files_of_one_name_both_go_and_a_subject_is_their_caption(self):
        (self.root / "a").mkdir()
        (self.root / "b").mkdir()
        first, second = self.root / "a" / "report.txt", self.root / "b" / "report.txt"
        first.write_bytes(b"first\n")
        second.write_bytes(b"second\n")
        code, _, err = self.reins(self.secretary, "send", "me@sec", "--subject", "Reports",
                                  "--attach", str(first), "--attach", str(second))
        self.assertEqual(code, 0, err)
        self.sync()
        one, two = self.fake.sent[-2:]
        self.assertEqual(one["caption"], "Reports")
        self.assertIn(b"first\n", one["multipart"])
        self.assertIn(b"second\n", two["multipart"])

    def test_a_long_file_name_is_cut_to_fit_and_keeps_its_extension(self):
        self.fake.push(document="长" * 150 + ".pdf", data=b"%PDF-1.7")
        self.sync()
        [message] = link.all_messages(self.queue)
        saved = Path(message["refs"][0]["path"])
        self.assertEqual(saved.read_bytes(), b"%PDF-1.7")
        self.assertTrue(saved.name.endswith(".pdf"))
        self.assertLessEqual(len(saved.name.encode("utf-8")), 200)

    def test_attachments_go_only_to_a_bridge_and_are_checked_first(self):
        image = self.root / "a.png"
        image.write_bytes(b"\x89PNG")
        code, _, err = self.reins(self.secretary, "send", "secretary", "-m", "x", "--attach", str(image))
        self.assertEqual(code, 2)
        self.assertIn("--attach reaches only a chat app bridge", err)
        code, _, err = self.reins(self.secretary, "send", "me@sec", "--attach", str(self.root / "missing.png"))
        self.assertEqual(code, 2)
        self.assertIn("is not a file", err)
        self.assertEqual(link.all_sent(self.queue), [])

    def test_old_attachments_go_with_their_messages(self):
        self.fake.push(photo=True)
        self.sync()
        folder = Path(link.all_messages(self.queue)[0]["refs"][0]["path"]).parent
        messages.maintain(self.queue, now=time.time() + 400 * 86400)
        self.assertFalse(folder.exists())

    def test_wrong_recipient_and_unpaired_are_refused(self):
        code, _, err = self.reins(self.secretary, "send", "boss@sec", "-m", "x")
        self.assertEqual(code, 2)
        self.assertIn("reaches me@sec", err)

    def test_wake_never_keeps_closed_sessions_closed(self):
        self.connect("--wake", "never")
        self.fake.push("no hurry")
        self.sync()
        [message] = link.all_messages(self.queue)
        self.assertEqual(message["local"]["wake"], "never")

    def test_failures_read_as_their_cause(self):
        self.fake.error["getUpdates"] = (409, "Conflict: terminated by other getUpdates request")
        bot = telegram.Telegram(TOKEN)
        with self.assertRaises(telegram.TelegramError) as raised:
            bridge_sync.receive_once(self.queue, "sec", bot, None, 0, BOT)
        self.assertIn("another program is receiving", telegram.diagnose(str(raised.exception)))
        self.fake.error = {"sendRichMessage": (403, "Forbidden: bot was blocked by the user")}
        code, out, err = self.reins(self.secretary, "send", "me@sec", "--json", "-m", "hello?")
        item = json.loads(out)
        self.sync()
        sent = link.load_sent(self.queue, item["id"])["sent"]
        self.assertEqual((sent["state"], sent["code"]), ("failed", "telegram_403"))
        methods = [method for method, _ in self.fake.calls]
        after = methods[methods.index("sendRichMessage"):]
        self.assertNotIn("sendMessage", after)  # a refusal is not sent plain in its place
        self.assertIn("blocked the bot", telegram.diagnose(sent["reason"]))

    def test_the_token_is_written_nowhere(self):
        self.fake.push("hi")
        self.sync()
        self.reins(self.secretary, "send", "me@sec", "-m", "report")
        self.sync()
        for path in (self.root / "reins").rglob("*"):
            if path.is_file():
                self.assertNotIn(TOKEN, path.read_text(encoding="utf-8", errors="replace"), path)

    def test_list_and_session_list_show_the_bridge(self):
        out = self.reins({}, "bridge", "list")[1]
        self.assertIn("@reins_test_bot -> secretary", out)
        rows = json.loads(self.reins({}, "session", "list", "--json")[1])
        self.assertIn("me@sec", [row["name"] for row in rows])


class ReplacementTests(BridgeTestCase):
    def test_a_bad_api_address_never_shows_the_token(self):
        os.environ[telegram.API_ENV] = "bad-base"
        with self.assertRaises(telegram.TelegramError) as raised:
            telegram.Telegram(TOKEN).check()
        self.assertNotIn(TOKEN, str(raised.exception))
        os.environ[telegram.API_ENV] = "http://bad host/"
        with self.assertRaises(telegram.TelegramError) as raised:
            telegram.Telegram(TOKEN).check()
        self.assertNotIn(TOKEN, str(raised.exception))

    def test_another_bot_needs_the_old_bridge_removed_first(self):
        self.pair()
        self.fake.push("old message")
        self.sync()
        bridge = link.load_bridge(self.queue, "sec")
        link.save_bridge(self.queue, dict(bridge, bot="another_bot", bot_id="7"))  # as if made with another bot
        code, _, err = self.reins({}, "bridge", "telegram", "--token-file", str(self.token_file), "--to", "secretary",
                                  "--name", "sec")
        self.assertEqual(code, 2)
        self.assertIn("first run: reins bridge remove sec", err)
        self.assertEqual(link.load_bridge(self.queue, "sec")["bot_id"], "7")  # nothing changed
        self.assertEqual(self.reins({}, "bridge", "remove", "sec")[0], 0)
        # Left behind by the old bot's poller after the removal: neither a fetched message nor a late cursor
        # write is taken by a bridge made again under the same name.
        link.spool_write(link.inbound(self.queue, "sec"), "u-99.json", json.dumps(
            {"kind": "message", "bot": "7", "update_id": 99, "message_id": 1, "text": "stale"}).encode())
        link.save_offset(self.queue, "sec", 100, "7")
        _, code = self.connect()
        self.assertIsNotNone(code)  # a new bridge pairs anew
        self.assertIsNone(link.load_offset(self.queue, "sec", BOT))
        messages.import_bridges(self.queue)
        self.assertNotIn("stale", [m["body"] for m in link.all_messages(self.queue)])


class UnpairedTests(BridgeTestCase):
    def test_sending_before_pairing_says_what_to_do(self):
        self.connect()
        code, _, err = self.reins(self.secretary, "send", "me@sec", "-m", "x")
        self.assertEqual(code, 2)
        self.assertIn("not paired yet", err)


if __name__ == "__main__":
    unittest.main()


class RealDaemonTests(BridgeTestCase):
    """A real daemon starts its own _bridge-sync, which polls and sends with no help from the test."""

    def test_messages_travel_both_ways_on_their_own(self):
        if os.name == "nt":
            raise unittest.SkipTest("POSIX process handling")
        import subprocess
        import sys
        self.pair()
        self.connect("--wake", "never")  # the daemon must not start a real Claude
        src = Path(__file__).resolve().parents[1] / "src"
        daemon = subprocess.Popen([sys.executable, "-m", "harness_reins", "daemon", "--interval", "0.2"],
                                  env=dict(self.base, PYTHONPATH=str(src)), stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            self.fake.push("are you there?")
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and not link.all_messages(self.queue):
                time.sleep(0.2)
            self.assertEqual([m["body"] for m in link.all_messages(self.queue)], ["are you there?"])
            self.assertEqual(self.reins(self.secretary, "send", "me@sec", "-m", "yes, here")[0], 0)
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and not any(s["text"] == "yes, here" for s in self.fake.sent):
                time.sleep(0.2)
            self.assertTrue(any(s["text"] == "yes, here" for s in self.fake.sent))
            self.assertTrue(bridge_sync.running(self.queue, "sec"))
        finally:
            daemon.terminate()
            daemon.wait(timeout=10)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and bridge_sync.running(self.queue, "sec"):
            time.sleep(0.2)
        self.assertFalse(bridge_sync.running(self.queue, "sec"))  # the poller ends with its daemon
