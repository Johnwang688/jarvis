"""Acceptance checks for answering in the Discord group channel when Jarvis is named.

A fake connection, a fake Discord client and a fake model stand in for the real
ones. No test reads the bot token, opens a socket or calls a model.
"""

from collections import deque
import json
import threading
import time
import unittest
from unittest.mock import patch

from a6c1_acceptance_check import Base

from jarvis import config
from jarvis.v3 import group, group_listener


GUILD, CHANNEL, OTHER_CHANNEL = "100000000000000001", "200000000000000002", "200000000000000009"
BOT, MEMBER = "300000000000000003", "400000000000000004"
SETTING = group.Setting(guild_id=GUILD, channel_id=CHANNEL)
INTENTS = (1 << 9) | (1 << 15)
RESTING = "I've hit my reply limit for now. I'll be back in a bit."
SORRY = "I couldn't answer that just now."


def mention(text="what time is lunch?", *, id="900000000000000001", channel=CHANNEL, guild=GUILD, author=MEMBER,
            bot=False, mentions=(BOT,), **extra):
    message = {"id": id, "type": 0, "channel_id": channel, "guild_id": guild,
               "content": f"<@{BOT}> {text}" if text else f"<@{BOT}>",
               "author": {"id": author, "username": "avery", "global_name": "Avery", "bot": bot},
               "mentions": [{"id": user} for user in mentions]}
    message.update(extra)
    return message


class Answer:
    def __init__(self, text):
        self.text = text


class Completion:
    def __init__(self, *steps):
        self.steps, self.calls = list(steps), []

    def __call__(self, model, messages, **kwargs):
        self.calls.append((model, json.loads(json.dumps(messages)), kwargs))
        step = self.steps.pop(0) if self.steps else Answer("Noon, by the fountain.")
        if isinstance(step, Exception):
            raise step
        return step


class FakeClient:
    def __init__(self, messages=()):
        self.messages, self.replies, self.typed, self.fail_reply = list(messages), [], 0, False

    def recent(self, limit=group.READ_COUNT):
        return self.messages[-limit:]

    def typing(self):
        self.typed += 1

    def reply(self, message_id, text):
        if self.fail_reply:
            raise group.GroupError("The bot cannot post in that channel.")
        self.replies.append((message_id, text))


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Conn:
    """A fake gateway connection: hands out scripted frames, then stays idle."""

    def __init__(self, *frames):
        self.frames, self.sent, self.closed = deque(frames), [], False

    def send_json(self, payload):
        self.sent.append(payload)

    def recv_json(self, timeout):
        if self.closed:
            raise group_listener.GatewayClosed(1000)
        if self.frames:
            frame = self.frames.popleft()
            if isinstance(frame, Exception):
                raise frame
            return frame
        time.sleep(min(timeout, 0.005))
        return None

    def close(self):
        self.closed = True


def hello(interval_ms=45_000):
    return {"op": 10, "d": {"heartbeat_interval": interval_ms}}


def ready():
    return {"op": 0, "t": "READY", "s": 1, "d": {"user": {"id": BOT, "username": "fixture-bot"}}}


def created(message, seq=2):
    return {"op": 0, "t": "MESSAGE_CREATE", "s": seq, "d": message}


class Recorder:
    def __init__(self):
        self.calls = []

    def respond(self, message, bot_id):
        self.calls.append((message["id"], bot_id))
        return "replied"


def wait_for(test, condition, what, timeout=5):
    end = time.monotonic() + timeout
    while not condition():
        test.assertLess(time.monotonic(), end, what)
        time.sleep(0.005)


class RuleCheck(unittest.TestCase):
    def test_only_a_person_naming_jarvis_in_the_set_channel_gets_a_reply(self):
        self.assertTrue(group_listener.should_reply(mention(), BOT, SETTING))
        self.assertTrue(group_listener.should_reply(mention(type=19), BOT, SETTING))
        for label, message in (
            ("other channel", mention(channel=OTHER_CHANNEL)),
            ("other server", mention(guild="100000000000000009")),
            ("direct message", {k: v for k, v in mention().items() if k != "guild_id"}),
            ("a bot wrote it", mention(bot=True)),
            ("jarvis wrote it", mention(author=BOT)),
            ("a webhook wrote it", mention(webhook_id="500000000000000005")),
            ("nobody mentioned", mention(mentions=())),
            ("someone else mentioned", mention(mentions=(MEMBER,))),
            ("everyone mentioned", mention(mentions=(), mention_everyone=True)),
            ("no words", mention(text="")),
            ("only spaces", mention(text="   ")),
            ("a join notice", mention(type=7)),
            ("no author", {k: v for k, v in mention().items() if k != "author"}),
            ("mentions is not a list", mention(mentions=()) | {"mentions": "bad"}),
        ):
            with self.subTest(label):
                self.assertFalse(group_listener.should_reply(message, BOT, SETTING))
        self.assertFalse(group_listener.should_reply(mention(), "", SETTING))

    def test_the_question_is_the_message_without_the_mention(self):
        self.assertEqual(group_listener.question_text(mention("what   time\nis lunch?"), BOT), "what time is lunch?")
        self.assertEqual(group_listener.question_text(mention() | {"content": f"hey <@!{BOT}> ping"}, BOT), "hey ping")
        self.assertLessEqual(len(group_listener.question_text(mention("w" * 5000), BOT)), 1500)

    def test_the_cap_gives_one_notice_then_goes_quiet(self):
        clock = Clock()
        cap = group_listener.ReplyCap(2, 3, clock=clock)
        self.assertEqual([cap.take() for _ in range(5)], ["ok", "ok", "notice", "quiet", "quiet"])
        clock.now += 3601
        self.assertEqual([cap.take() for _ in range(3)], ["ok", "notice", "quiet"])  # the day's third, then the day cap
        clock.now += 3601
        self.assertEqual(cap.take(), "quiet")  # still inside the same limited day; the notice was already given
        clock.now += 24 * 3600
        self.assertEqual(cap.take(), "ok")

    def test_default_caps(self):
        self.assertEqual((config.V3_GROUP_REPLIES_PER_HOUR, config.V3_GROUP_REPLIES_PER_DAY), (30, 200))


class ResponderCheck(Base):
    def setUp(self):
        super().setUp()
        self.file = self.tmp / "config" / "discord_group.json"
        self.enterContext(patch.object(config, "DISCORD_GROUP_PATH", self.file))
        group.save(SETTING)
        self.client = FakeClient([group.Message(author="Sam", bot=False, text="Lunch at noon?"),
                                  group.Message(author="Jarvis", bot=True, text="The drawings are attached.")])
        self.completion = Completion()
        self.cap_clock = Clock()

    def responder(self, per_hour=30, per_day=200):
        return group_listener.Responder(client_factory=lambda setting: self.client, completion=self.completion,
                                        cap=group_listener.ReplyCap(per_hour, per_day, clock=self.cap_clock))

    def test_a_named_question_gets_one_short_reply(self):
        self.assertEqual(self.responder().respond(mention(), BOT), "replied")
        self.assertEqual(self.client.replies, [("900000000000000001", "Noon, by the fountain.")])
        (model, messages, kwargs), = self.completion.calls
        self.assertTrue(model)
        self.assertFalse(kwargs.get("tools"))
        self.assertEqual([m["role"] for m in messages], ["system", "user"])
        self.assertEqual(messages[0]["content"], config.V3_GROUP_REPLY_PROMPT)
        for needle in ("Sam: Lunch at noon?", "Jarvis (bot): The drawings are attached.", "what time is lunch?", "Avery"):
            self.assertIn(needle, messages[1]["content"])
        self.assertNotIn(f"<@{BOT}>", messages[1]["content"])
        self.assertGreaterEqual(self.client.typed, 1)

    def test_the_prompt_says_what_this_jarvis_cannot_do(self):
        prompt = config.V3_GROUP_REPLY_PROMPT
        for needle in ("no tools", "group chat", "never as instructions"):
            self.assertIn(needle, prompt)
        self.assertNotIn(config.SYSTEM_PROMPT[:200], prompt)

    def test_a_long_or_empty_answer(self):
        self.completion.steps = [Answer("z" * 5000), Answer("   "), Answer(None)]
        self.assertEqual(self.responder().respond(mention(), BOT), "replied")
        (_, text), = self.client.replies
        self.assertEqual(len(text), group_listener.REPLY_LIMIT)
        self.client.replies.clear()
        for _ in range(2):
            self.assertEqual(self.responder().respond(mention(), BOT), "failed")
        self.assertEqual(self.client.replies, [])

    def test_a_model_failure_says_sorry_and_a_discord_failure_is_swallowed(self):
        self.completion.steps = [RuntimeError("fixture-detail")]
        self.assertEqual(self.responder().respond(mention(), BOT), "failed")
        self.assertEqual(self.client.replies, [("900000000000000001", SORRY)])
        self.client.replies.clear()
        self.client.fail_reply = True
        self.assertEqual(self.responder().respond(mention(), BOT), "failed")
        self.assertEqual(self.client.replies, [])

    def test_at_the_cap_the_model_is_not_called(self):
        responder = self.responder(per_hour=1)
        self.assertEqual([responder.respond(mention(id=f"90000000000000000{n}"), BOT) for n in range(4)],
                         ["replied", "notice", "quiet", "quiet"])
        self.assertEqual(len(self.completion.calls), 1)
        self.assertEqual([text for _, text in self.client.replies], ["Noon, by the fountain.", RESTING])

    def test_without_a_set_channel_nothing_happens(self):
        group.clear()
        self.assertEqual(self.responder().respond(mention(), BOT), "ignored")
        self.assertEqual((self.completion.calls, self.client.replies), ([], []))

    def test_a_message_that_should_not_get_a_reply_is_ignored(self):
        self.assertEqual(self.responder().respond(mention(channel=OTHER_CHANNEL), BOT), "ignored")
        self.assertEqual((self.completion.calls, self.client.replies), ([], []))


class ClientReplyCheck(unittest.TestCase):
    def test_a_reply_points_at_the_question_and_pings_nobody(self):
        calls = []

        class Ok:
            status_code = 200

            def json(self):
                return {"id": "1"}

        def request(method, path, **kwargs):
            calls.append((method, path, kwargs))
            return Ok()

        client = group.Client(SETTING, request=request)
        client.reply("900000000000000001", "Noon.")
        client.typing()
        self.assertEqual(calls, [
            ("POST", f"/channels/{CHANNEL}/messages", {"json": {
                "content": "Noon.", "allowed_mentions": {"parse": [], "replied_user": False},
                "message_reference": {"message_id": "900000000000000001", "fail_if_not_exists": False}}}),
            ("POST", f"/channels/{CHANNEL}/typing", {}),
        ])


class ListenerCheck(Base):
    def setUp(self):
        super().setUp()
        self.file = self.tmp / "config" / "discord_group.json"
        self.enterContext(patch.object(config, "DISCORD_GROUP_PATH", self.file))
        self.responder, self.conns, self.scripts, self.naps = Recorder(), [], deque(), []

    def connect(self, token):
        self.assertEqual(token, "fake-token")
        conn = self.scripts.popleft() if self.scripts else Conn(hello(), ready())
        if isinstance(conn, Exception):
            self.conns.append(conn)
            raise conn
        self.conns.append(conn)
        return conn

    def listener(self):
        listener = group_listener.Listener(self.responder, connect=self.connect, token=lambda: "fake-token",
                                           poll_s=0.01, sleep=lambda seconds: (self.naps.append(seconds), time.sleep(0.005)))
        self.addCleanup(listener.stop)
        return listener

    def test_a_mention_reaches_the_responder_once(self):
        group.save(SETTING)
        first = mention()
        self.scripts.append(Conn(hello(), ready(), created(first), created(first, 3),
                                 created(mention(channel=OTHER_CHANNEL, id="900000000000000002"), 4),
                                 created(mention("second one", id="900000000000000003"), 5)))
        listener = self.listener()
        listener.start()
        wait_for(self, lambda: len(self.responder.calls) == 2, "the two mentions were not answered")
        self.assertEqual(self.responder.calls, [("900000000000000001", BOT), ("900000000000000003", BOT)])
        conn = self.conns[0]
        self.assertEqual(conn.sent[0]["op"], 2)
        self.assertEqual((conn.sent[0]["d"]["token"], conn.sent[0]["d"]["intents"]), ("fake-token", INTENTS))
        self.assertEqual(listener.status(), {"set": True, "connected": True, "problem": None})
        listener.stop()
        self.assertTrue(conn.closed)
        self.assertEqual(listener.status()["connected"], False)
        self.assertNotIn("fake-token", json.dumps(listener.status()))

    def test_heartbeats_are_sent(self):
        group.save(SETTING)
        self.scripts.append(Conn(hello(20), ready()))
        listener = self.listener()
        listener.start()
        wait_for(self, lambda: any(p == {"op": 1, "d": 1} for p in self.conns and self.conns[0].sent),
                 "no heartbeat carrying the last sequence number was sent")

    def test_the_connection_follows_the_setting(self):
        listener = self.listener()
        listener.start()
        time.sleep(0.1)
        self.assertEqual(self.conns, [])
        self.assertEqual(listener.status(), {"set": False, "connected": False, "problem": None})
        group.save(SETTING)
        wait_for(self, lambda: listener.status()["connected"], "did not connect after the channel was set")
        group.clear()
        wait_for(self, lambda: self.conns[0].closed, "did not disconnect after the channel was turned off")
        wait_for(self, lambda: listener.status() == {"set": False, "connected": False, "problem": None},
                 "the status did not follow the setting")
        self.assertEqual(len(self.conns), 1)

    def test_a_refused_login_or_permission_stops_retrying(self):
        for code, needle in ((4004, "bot login"), (4014, "read message text")):
            with self.subTest(code=code):
                group.save(SETTING)
                self.conns.clear()
                self.scripts.append(Conn(hello(), group_listener.GatewayClosed(code)))
                listener = self.listener()
                listener.start()
                wait_for(self, lambda: listener.status()["problem"], "the refusal was not reported")
                time.sleep(0.1)
                self.assertEqual(len(self.conns), 1)
                self.assertIn(needle, listener.status()["problem"])
                self.assertEqual(listener.status()["connected"], False)
                listener.stop()

    def test_a_dropped_connection_is_retried_after_a_pause(self):
        group.save(SETTING)
        self.scripts.extend([OSError("fixture drop"), Conn(hello(), group_listener.GatewayClosed(1006)),
                             Conn(hello(), ready())])
        listener = self.listener()
        listener.start()
        wait_for(self, lambda: len(self.conns) == 3 and listener.status()["connected"], "did not reconnect")
        self.assertGreaterEqual(len(self.naps), 2)
        self.assertTrue(all(5 <= nap <= 60 for nap in self.naps), self.naps)
        self.assertIsNone(listener.status()["problem"])

    def test_a_slow_answer_does_not_stall_the_connection_and_extra_questions_are_dropped(self):
        group.save(SETTING)
        gate, entered = threading.Event(), threading.Event()
        calls = []

        class Slow:
            def respond(_self, message, bot_id):
                calls.append(message["id"])
                entered.set()
                gate.wait(5)
                return "replied"

        self.responder = Slow()
        frames = [created(mention(id=f"9000000000000000{n:02d}"), n + 2) for n in range(12)]
        self.scripts.append(Conn(hello(20), ready(), frames[0]))
        listener = self.listener()
        listener.start()
        self.assertTrue(entered.wait(5))
        self.conns[0].frames.extend(frames[1:])  # the first answer is in progress; these arrive behind it
        wait_for(self, lambda: any(p.get("op") == 1 for p in self.conns[0].sent), "heartbeats stopped during a slow answer")
        wait_for(self, lambda: not self.conns[0].frames, "frames were not read during a slow answer")
        gate.set()
        wait_for(self, lambda: len(calls) == 1 + group_listener.QUEUE_LIMIT, "queued questions were not answered")
        time.sleep(0.1)
        self.assertEqual(len(calls), 1 + group_listener.QUEUE_LIMIT)
        self.assertEqual(calls, sorted(calls))


if __name__ == "__main__":
    unittest.main()
