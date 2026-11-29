"""The desktop bridge session across stops, restarts and a second bridge."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import tempfile
from threading import Event
import time
import unittest
from unittest.mock import patch

from jarvis import desktop
from jarvis.v3.daemon import Daemon
from windows import desktopwire


@contextmanager
def bridge(address, key):
    with socket.create_connection(address, timeout=2) as peer, peer.makefile("rwb") as stream:
        desktopwire.prove_windows(stream, key)
        yield peer, stream


def fake_key(folder):
    path = Path(folder) / "fake-key"
    path.write_bytes(b"ab" * 32)
    path.chmod(0o600)
    return path


class DesktopLifecycleCheck(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="desktop-lifecycle-")
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.key_path = fake_key(self.folder)
        self.key = desktopwire.private_key(self.key_path)

    def session(self, **options):
        session = desktop.DesktopSession(port=0, key_path=self.key_path, **options)
        self.addCleanup(session.stop)
        session.start()
        return session, ("127.0.0.1", session.bound_port)

    def test_a_request_waiting_across_a_restart_does_not_run(self):
        session, _ = self.session(managed=True)
        waiting, resume = Event(), Event()
        wait = session.wait_for_bridge

        def pause(timeout):
            waiting.set()
            if not resume.wait(3):
                raise AssertionError("the restart did not complete")
            return wait(timeout)

        with ThreadPoolExecutor() as pool, patch.object(session, "wait_for_bridge", pause):
            pending = pool.submit(session.request, "ping", timeout=2)
            try:
                self.assertTrue(waiting.wait(2))
                session.stop()
                session.start()
                with bridge(("127.0.0.1", session.bound_port), self.key) as (peer, stream):
                    self.assertTrue(wait(2))
                    resume.set()
                    with self.assertRaises(desktop.DesktopError):
                        pending.result(timeout=2)
                    # Nothing was sent to the bridge that connected after the restart.
                    peer.settimeout(0.3)
                    with self.assertRaises(TimeoutError):
                        peer.recv(1, socket.MSG_PEEK)
            finally:
                resume.set()

    def answer(self, stream, result=None, *, op="ping"):
        request = desktopwire.wire.read_json(stream)
        self.assertEqual(request["op"], op)
        desktopwire.wire.send_json(stream, {"id": request["id"], "ok": True, "result": result or {}})

    def in_use(self, session, peer):
        """Wait until the session's connection is the one to `peer`."""
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            conn = session._conn
            try:
                if conn is not None and conn.getpeername() == peer.getsockname():
                    return
            except OSError:
                pass
            time.sleep(0.01)
        self.fail("the newer bridge did not come into use")

    def test_a_second_bridge_waits_for_the_request_in_flight(self):
        session, address = self.session()
        with (ThreadPoolExecutor() as pool, patch.object(desktop, "LIVENESS_TIMEOUT", 0.3),
              bridge(address, self.key) as (peer, first)):
            self.assertTrue(session.wait_for_bridge(2))
            pending = pool.submit(session.request, "ping", timeout=5)
            request = desktopwire.wire.read_json(first)
            with bridge(address, self.key) as (_, second):
                peer.settimeout(0.5)
                with self.assertRaises(TimeoutError):
                    peer.recv(1, socket.MSG_PEEK)
                desktopwire.wire.send_json(first, {"id": request["id"], "ok": True})
                self.assertEqual(pending.result(timeout=2), {})
                # The first bridge is then asked whether it still answers. It stays silent here,
                # so the newer bridge becomes the one in use.
                self.assertEqual(desktopwire.wire.read_json(first)["op"], "ping")
                later = pool.submit(session.request, "ping", timeout=5)
                self.answer(second, {"n": 2})
                self.assertEqual(later.result(timeout=2), {"n": 2})

    def test_a_second_paired_bridge_does_not_replace_one_that_answers(self):
        session, address = self.session(managed=True)
        with ThreadPoolExecutor() as pool, bridge(address, self.key) as (_, first):
            self.assertTrue(session.wait_for_bridge(2))
            with bridge(address, self.key) as (_, second):
                self.answer(first)
                # The newcomer is told to exit, then closed.
                self.assertEqual(desktopwire.wire.read_json(second), {"id": 0, "op": "quit"})
                self.assertEqual(second.readline(), b"")
            later = pool.submit(session.request, "windows", timeout=5)
            self.answer(first, {"n": 1}, op="windows")
            self.assertEqual(later.result(timeout=2), {"n": 1})

    def test_a_second_paired_bridge_replaces_one_whose_connection_closed(self):
        session, address = self.session(managed=True)
        with ThreadPoolExecutor() as pool:
            with bridge(address, self.key):
                self.assertTrue(session.wait_for_bridge(2))
            with bridge(address, self.key) as (peer, second):
                self.in_use(session, peer)
                later = pool.submit(session.request, "windows", timeout=5)
                self.answer(second, {"n": 2}, op="windows")
                self.assertEqual(later.result(timeout=3), {"n": 2})

    def test_two_redialing_bridges_do_not_take_turns(self):
        # Seen live: two bridges were running. Each took the connection from the other on every
        # redial, so a click aimed with a window listed a moment earlier found a bridge that
        # had never listed it.
        session, address = self.session(managed=True)
        done = Event()
        paired = {"one": Event(), "two": Event()}

        def redialing_bridge(name):
            while not done.is_set():
                try:
                    with bridge(address, self.key) as (peer, stream):
                        paired[name].set()
                        peer.settimeout(None)
                        listed = set()  # a bridge that has just connected knows no windows
                        while line := stream.readline():
                            request = json.loads(line)
                            if request["op"] == "quit":
                                return
                            if request["op"] == "windows":
                                listed.add(name)
                            known = request["op"] != "window_probe" or request["window"] in listed
                            desktopwire.wire.send_json(stream, {
                                "id": request["id"], "ok": known, "result": {"window": name},
                                "error": "Refused: Unknown window. List windows first."})
                except (OSError, desktopwire.wire.LinkError):
                    pass
                done.wait(0.05)

        with ThreadPoolExecutor() as pool:
            workers = [pool.submit(redialing_bridge, name) for name in ("one", "two")]
            try:
                self.assertTrue(session.wait_for_bridge(2))
                # Both bridges have dialed and paired before anything is asked.
                for name, event in paired.items():
                    self.assertTrue(event.wait(3), name)
                for _ in range(3):
                    window = session.request("windows", timeout=2, require_pair=True)["window"]
                    done.wait(0.3)  # several redials of the other bridge
                    probed = session.request("window_probe", timeout=2, require_pair=True, window=window)
                    self.assertEqual(probed, {"window": window})
            finally:
                done.set()
                session.stop()
            for worker in workers:
                worker.result(timeout=3)

    def test_quit_bridge_tells_the_connected_bridge_to_exit(self):
        session, address = self.session(managed=True)
        self.assertTrue(session.quit_bridge())  # none connected: nothing was left untold
        with bridge(address, self.key) as (_, stream):
            self.assertTrue(session.wait_for_bridge(2))
            self.assertTrue(session.quit_bridge())
            self.assertEqual(desktopwire.wire.read_json(stream), {"id": 0, "op": "quit"})
            self.assertEqual(stream.readline(), b"")
        self.assertFalse(session.connected)

    def test_quit_bridge_does_not_wait_for_a_stuck_request(self):
        session, address = self.session(managed=True)
        with (ThreadPoolExecutor() as pool, patch.object(desktop, "LIVENESS_TIMEOUT", 0.2),
              bridge(address, self.key) as (_, stream)):
            self.assertTrue(session.wait_for_bridge(2))
            pending = pool.submit(session.request, "window_click", timeout=8)
            desktopwire.wire.read_json(stream)
            started = time.monotonic()
            self.assertFalse(session.quit_bridge())
            self.assertLess(time.monotonic() - started, 2)
            with self.assertRaises(desktop.DesktopError):
                pending.result(timeout=2)
            self.assertFalse(session.connected)

    def test_stop_ends_a_request_while_a_second_bridge_waits(self):
        session, address = self.session(managed=True)
        with ThreadPoolExecutor() as pool, bridge(address, self.key) as (_, first):
            self.assertTrue(session.wait_for_bridge(2))
            pending = pool.submit(session.request, "ping", timeout=8)
            desktopwire.wire.read_json(first)
            with bridge(address, self.key):
                pool.submit(session.stop).result(timeout=3)
                with self.assertRaises(desktop.DesktopError):
                    pending.result(timeout=2)
        self.assertIsNone(session.bound_port)
        self.assertFalse(session.connected)

    def test_stop_closes_an_unfinished_handshake(self):
        session, address = self.session(managed=True)
        with socket.create_connection(address, timeout=2) as peer:
            # Connected, but no hello sent: the session is mid-handshake.
            deadline = Event()
            for _ in range(100):
                if session._handshake is not None:
                    break
                deadline.wait(0.01)
            self.assertIsNotNone(session._handshake)
            started = time.monotonic()
            session.stop()
            # Left open, the socket would hold stop() until the 3 second hello wait ran out.
            self.assertLess(time.monotonic() - started, 2)
            peer.settimeout(2)
            self.assertEqual(peer.recv(1), b"")

    def test_asking_a_managed_session_for_status_opens_nothing(self):
        with patch.dict(os.environ, {"JARVIS_DESKTOP_DRIVE": "0"}):
            daemon = Daemon(port=0, data_dir=self.folder / "data", jobs=())
            try:
                daemon.start()
                with patch.object(desktop, "CONNECT_GRACE", 0):
                    self.assertIsInstance(daemon.desktop.status(), str)
                self.assertIsNone(daemon.desktop.bound_port)
            finally:
                daemon.stop()

    def test_the_older_status_command_copes_with_a_daemon_holding_the_port(self):
        with patch.dict(os.environ, {"JARVIS_DESKTOP_DRIVE": "1"}):
            daemon = Daemon(port=0, data_dir=self.folder / "data", jobs=())
            try:
                daemon.start()
                older = desktop.DesktopSession(daemon.desktop.bound_port)
                try:
                    with patch.object(desktop, "CONNECT_GRACE", 0):
                        text = older.status()
                    self.assertIn("Another Jarvis process holds the desktop bridge port", text)
                finally:
                    older.stop()
            finally:
                daemon.stop()


if __name__ == "__main__":
    unittest.main()
