"""In-process review checks for Discord group listener recovery and delivery."""

import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx

from jarvis import config, llm, models
from jarvis.tools import discord
from jarvis.v3 import group, group_listener
from group_listener_check import BOT, Clock, Conn, FakeClient, SETTING, created, hello, mention, ready


class ReviewCheck(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "group.json"
        group.save(SETTING, self.path)

    def test_reconnect_after_heartbeat_goes_unacknowledged(self):
        clock = Clock()
        listener = group_listener.Listener(
            Mock(), path=self.path, token=lambda: "fake-token", sleep=Mock(), poll_s=30,
        )
        first = Conn(hello(1000), ready())

        def recv(timeout):
            if first.frames:
                return first.frames.popleft()
            clock.now += timeout
            if clock.now >= 1005:
                listener._stop.set()
            return None

        def reconnect():
            listener._stop.set()
            return Conn()

        first.recv_json = recv

        def connect(_token):
            return first if connector.call_count == 1 else reconnect()

        connector = Mock(side_effect=connect)
        listener._connect = connector
        with patch.object(group_listener, "time", SimpleNamespace(monotonic=clock)):
            listener._serve()
        self.assertEqual(connector.call_count, 2, "A timeout-only connection stayed in use after a missed heartbeat ACK.")

    def test_hello_timeout_enters_backoff(self):
        clock = Clock()
        conn = Conn()
        listener = group_listener.Listener(
            Mock(), path=self.path, token=lambda: "fake-token", connect=Mock(return_value=conn),
        )

        def recv(timeout):
            clock.now += timeout
            if clock.now >= 1010:
                listener._stop.set()
            return None

        def pause(_seconds):
            listener._stop.set()

        conn.recv_json = recv
        listener._pause = Mock(side_effect=pause)
        with patch.object(group_listener, "time", SimpleNamespace(monotonic=clock)):
            listener._serve()
        listener._pause.assert_called_once_with(5)
        self.assertTrue(conn.closed)
        self.assertFalse(listener.status()["connected"])

    def test_connect_finishing_after_stop_closes_without_identifying(self):
        entered, release, closed = threading.Event(), threading.Event(), threading.Event()
        conn = Conn(hello(), ready())
        conn.close = Mock(side_effect=closed.set)

        def connect(_token):
            entered.set()
            release.wait(2)
            return conn

        listener = group_listener.Listener(Mock(), path=self.path, token=lambda: "fake-token", connect=connect)
        listener.stop()
        listener.start()
        try:
            self.assertTrue(entered.wait(1))
            with patch.object(group_listener, "_STOP_GRACE", 0):
                listener.stop()
            self.assertFalse(listener.status()["connected"])
        finally:
            release.set()
            listener.stop()
        self.assertTrue(closed.is_set())
        self.assertEqual(conn.sent, [])
        self.assertFalse(listener.status()["connected"])

    def test_exact_sliding_window_edges(self):
        clock = Clock()
        hour = group_listener.ReplyCap(1, 2, clock=clock)
        day = group_listener.ReplyCap(2, 1, clock=clock)
        self.assertEqual((hour.take(), day.take()), ("ok", "ok"))
        clock.now = 4599.5
        self.assertEqual(hour.take(), "notice")
        clock.now = 4600
        self.assertEqual(hour.take(), "ok")
        clock.now = 87399.5
        self.assertEqual(day.take(), "notice")
        clock.now = 87400
        self.assertEqual(day.take(), "ok")

    def test_backoff_grows_to_ceiling_and_resets_after_ready(self):
        dropped = OSError("Fixture disconnect")
        connected = Conn(hello(), ready(), dropped)
        attempts = [dropped] * 5 + [connected, dropped, Conn()]
        listener = group_listener.Listener(Mock(), path=self.path, token=lambda: "fake-token")

        def connect(_token):
            attempt = attempts.pop(0)
            if not attempts:
                listener._stop.set()
            if isinstance(attempt, Exception):
                raise attempt
            return attempt

        listener._connect = connect
        listener._pause = Mock()
        with self.assertLogs(group_listener.LOG, "WARNING"):
            listener._serve()
        self.assertEqual([call.args[0] for call in listener._pause.call_args_list],
                         [5, 10, 20, 40, 60, 5, 10])

    def test_malformed_ready_opcode_does_not_mark_connection_ready(self):
        listener = group_listener.Listener(Mock(), path=self.path)
        conn = Conn(hello(), ready() | {"op": False})
        observed = []

        def recv(_timeout):
            if conn.frames:
                return conn.frames.popleft()
            observed.append(listener.status()["connected"])
            listener._stop.set()
            return None

        conn.recv_json = recv
        try:
            listener._session(conn, "fake-token")
        except ValueError:
            pass  # Rejecting the whole malformed frame is also valid.
        self.assertNotIn(True, observed, "A malformed READY opcode was accepted as a dispatch event.")

    def test_message_edits_are_ignored(self):
        listener = group_listener.Listener(Mock(), path=self.path)
        conn = Conn(hello(), ready(), created(mention()) | {"t": "MESSAGE_UPDATE"})

        def recv(_timeout):
            if conn.frames:
                return conn.frames.popleft()
            listener._stop.set()
            return None

        conn.recv_json = recv
        listener._session(conn, "fake-token")
        self.assertFalse(listener._questions)

    def test_malformed_message_types_and_mentions_are_ignored(self):
        self.assertFalse(group_listener.should_reply(mention(type=False), BOT, SETTING))
        mentions = [{"id": BOT}, {"id": None}]
        self.assertFalse(group_listener.should_reply(mention() | {"mentions": mentions}, BOT, SETTING))

    def test_turning_off_channel_during_completion_suppresses_delivery(self):
        client = FakeClient()

        def completion(*_args, **_kwargs):
            group.clear(self.path)
            return SimpleNamespace(text="Fixture answer")

        responder = group_listener.Responder(
            path=self.path, client_factory=lambda _: client, completion=completion,
        )
        with patch.object(models, "tier", return_value="fake-model"):
            responder.respond(mention(), BOT)
        self.assertFalse(group.configured(self.path))
        self.assertFalse(client.replies, "An in-flight answer posted after the group was turned off.")


if __name__ == "__main__":
    unittest.main()
