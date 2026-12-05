"""Exercise the group gateway adapters and daemon wiring with fakes."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from jarvis import config
from jarvis.v3 import group, group_listener
from group_listener_check import Conn, FakeClient, SETTING, created, hello, mention, ready, wait_for


class GatewayAdapters(unittest.TestCase):
    def test_default_connect_translates_frames_and_timeouts(self):
        class SocketTimeout(Exception):
            pass

        socket = Mock()
        socket.recv_data.side_effect = [
            SocketTimeout(),
            (1, b'{"op":10}'),
            (8, b"\x0f\xae" b"fake-close-reason"),
            (8, b""),
        ]
        websocket = SimpleNamespace(
            create_connection=Mock(return_value=socket),
            WebSocketTimeoutException=SocketTimeout,
        )
        with patch.dict(sys.modules, websocket=websocket):
            conn = group_listener._connect("fake-token")
        websocket.create_connection.assert_called_once_with(
            "wss://gateway.discord.gg/?v=10&encoding=json", timeout=4.0,
        )
        conn.send_json({"op": 1, "d": 2})
        self.assertEqual(json.loads(socket.send.call_args.args[0]), {"op": 1, "d": 2})
        self.assertIsNone(conn.recv_json(0.25))
        self.assertEqual(conn.recv_json(0.5), {"op": 10})
        socket.settimeout.assert_called_with(0.5)
        for code in (4014, 0):
            with self.assertRaises(group_listener.GatewayClosed) as raised:
                conn.recv_json(0.5)
            self.assertEqual(raised.exception.code, code)
            self.assertNotIn("fake-close-reason", str(raised.exception))
        conn.close()
        socket.close.assert_called_once_with(timeout=0)

    def test_the_default_token_reader_uses_the_discord_bundle(self):
        from jarvis.tools import discord

        with patch.object(discord, "_load_bundle", return_value={"bot_token": "fake-token"}) as load:
            self.assertEqual(group_listener._read_token(), "fake-token")
        load.assert_called_once_with()

    def test_missing_token_stops_without_connecting(self):
        from jarvis.tools import discord

        problem = "Fixture Discord bundle is missing."
        with TemporaryDirectory() as tmp:
            setting_path = Path(tmp) / "group.json"
            group.save(SETTING, setting_path)
            connect = Mock()
            listener = group_listener.Listener(Mock(), path=setting_path, connect=connect)
            with patch.object(discord, "_load_bundle", side_effect=discord.DiscordError(problem)):
                try:
                    listener.start()
                    wait_for(self, lambda: listener.status()["problem"] is not None, "no token failure")
                    self.assertEqual(listener.status(), {"set": True, "connected": False, "problem": problem})
                finally:
                    listener.stop()
            connect.assert_not_called()


class ReplyConfiguration(unittest.TestCase):
    def test_caps_read_positive_integers_from_the_environment(self):
        code = (
            "from jarvis import config; "
            "print(config.V3_GROUP_REPLIES_PER_HOUR, config.V3_GROUP_REPLIES_PER_DAY)"
        )
        cases = (("1", "450", "1 450"), ("", "invalid", "30 200"),
                 ("0", "-10", "30 200"), ("5.5", " 27 ", "30 27"))
        with TemporaryDirectory() as home:
            for hourly, daily, expected in cases:
                with self.subTest(hourly=hourly, daily=daily):
                    env = dict(os.environ, HOME=home, JARVIS_GROUP_REPLIES_PER_HOUR=hourly,
                               JARVIS_GROUP_REPLIES_PER_DAY=daily)
                    result = subprocess.run([sys.executable, "-c", code], env=env, timeout=15,
                                            check=True, capture_output=True, text=True)
                    self.assertEqual(result.stdout.strip(), expected)


class DaemonWiring(unittest.TestCase):
    def make_daemon(self, **kwargs):
        from jarvis.v3 import daemon

        self.server = Mock(server_address=("127.0.0.1", 12345))
        self.bind = self.enterContext(patch.object(daemon, "ThreadingHTTPServer", return_value=self.server))
        self.enterContext(patch.object(daemon.Daemon, "_start_voice_link"))
        self.enterContext(patch.object(daemon.Daemon, "_new_voice", return_value=(None, None, None)))
        self.enterContext(patch.object(config, "desktop_drive", return_value=False))
        data_dir = Path(self.enterContext(TemporaryDirectory())) / "v3"
        agent = daemon.Daemon(port=0, data_dir=data_dir, phone_host=None, jobs=(),
                              browser=Mock(), chat=Mock(), **kwargs)
        self.addCleanup(agent.stop)
        return agent

    def status(self):
        handler = self.bind.call_args.args[1]
        return handler.phone_services.status()["group"]

    def test_supplied_listener_starts_after_status_is_available_and_stops(self):
        group_status = {"set": True, "connected": True, "problem": None}
        listener = Mock()
        listener.status.return_value = group_status
        agent = self.make_daemon(group_listener=listener)

        def check_status_on_start():
            self.assertEqual(agent.address, self.server.server_address)
            self.assertEqual(self.status(), group_status)

        listener.start.side_effect = check_status_on_start
        agent.start()
        agent.start()
        self.assertEqual(self.status(), group_status)
        agent.stop()
        agent.stop()
        listener.start.assert_called_once_with()
        listener.stop.assert_called_once_with()

    def test_default_daemon_does_not_import_websocket_or_read_a_token(self):
        from jarvis.tools import discord

        self.assertNotIn("websocket", sys.modules)
        with patch.dict(sys.modules, websocket=None), patch.object(
            discord, "_load_bundle", side_effect=AssertionError("Unexpected token read"),
        ) as load:
            agent = self.make_daemon()
            agent.start()
            self.assertEqual(self.status(), {"set": False, "connected": False, "problem": None})
            agent.stop()
            load.assert_not_called()


class PrivateLogging(unittest.TestCase):
    def test_warnings_do_not_include_channel_content_or_credentials(self):
        from jarvis import llm, models

        data = mention("fake-question-marker")
        data["author"]["global_name"] = "fake-display-name-marker"
        token = "fake-token-marker"
        sentinels = (token, data["id"], data["author"]["id"], data["author"]["global_name"],
                     "fake-question-marker", "fake-close-reason")
        detail = " ".join(sentinels)
        client = FakeClient()
        client.typing = Mock(side_effect=group.GroupError(detail))
        conn = Conn(hello(), ready(), created(data))
        backoff = Mock()
        with TemporaryDirectory() as tmp:
            setting_path = Path(tmp) / "group.json"
            group.save(SETTING, setting_path)
            responder = group_listener.Responder(path=setting_path, client_factory=lambda _: client)
            listener = group_listener.Listener(
                responder, path=setting_path, token=lambda: token,
                connect=Mock(side_effect=[OSError(detail), conn]), sleep=backoff, poll_s=0.01,
            )
            try:
                with patch.object(models, "tier", return_value="fake-model"), patch.object(
                    llm, "chat", side_effect=RuntimeError(detail),
                ) as completion, self.assertLogs(group_listener.LOG, "WARNING") as logs:
                    listener.start()
                    wait_for(self, lambda: bool(client.replies), "fallback reply was not sent")
                    detail_error = group_listener.GatewayClosed(4013)
                    detail_error.args = (detail,)
                    conn.frames.append(detail_error)
                    wait_for(self, lambda: listener.status()["problem"] is not None, "no intent failure")
                    self.assertEqual(completion.call_args.kwargs, {"max_tokens": 700, "cache": False})
                    self.assertEqual(client.replies, [(data["id"], "I couldn't answer that just now.")])
            finally:
                listener.stop()
        backoff.assert_called_once_with(5)
        self.assertEqual([record.getMessage() for record in logs.records], [
            "Group gateway connection failed.", "Group typing failed.",
            "Group completion failed.", "Group gateway closed (4013).",
        ])
        for sentinel in sentinels:
            self.assertNotIn(sentinel, "\n".join(logs.output))
            self.assertNotIn(sentinel, json.dumps(listener.status()))


if __name__ == "__main__":
    unittest.main()
