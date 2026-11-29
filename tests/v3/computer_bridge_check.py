"""Exercise the scoped window-front operation and the serve loop with fake Win32 calls."""

import ast
import json
from pathlib import Path
import socket
import tempfile
import threading
import traceback
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from windows import desktopwire

from tests.v2.desktop_guard_check import FakeDesktop
from windows.desktopguard import Guard, Refused


BRIDGE = Path(__file__).resolve().parents[2] / "windows" / "bridge.py"


def load_front(guard, desktop, force_foreground):
    tree = ast.parse(BRIDGE.read_text(encoding="utf-8"))
    wanted = {"WindowsDesktop", "op_window_front", "_scoped_window_op"}
    table = next(node for node in tree.body if isinstance(node, ast.Assign)
                 and isinstance(node.targets[0], ast.Name) and node.targets[0].id == "_WINDOW_OPS")
    scope = {node.id: Mock(side_effect=AssertionError("Unexpected window operation"))
             for node in table.value.values}
    scope.update(Refused=Refused, _WINDOW_GUARD=guard, _WINDOW_DESKTOP=desktop,
                 _force_foreground=force_foreground, os=SimpleNamespace(getpid=lambda: 1),
                 time=SimpleNamespace(sleep=Mock()))
    nodes = [node for node in tree.body if getattr(node, "name", None) in wanted or node is table]
    exec(compile(ast.Module(nodes, []), str(BRIDGE), "exec"), scope)
    return scope


class ComputerBridgeCheck(unittest.TestCase):
    def setUp(self):
        self.desktop = FakeDesktop()
        self.guard = Guard(self.desktop)
        self.desktop.front = 20
        self.req = {"window": self.guard.windows()[0]["window"], "scope": "fake-scope"}
        self.force = Mock(side_effect=self.raise_target)
        scope = load_front(self.guard, self.desktop, self.force)
        self.call = scope["_scoped_window_op"]
        self.desktop._process_info = Mock(return_value=("fake-bridge.exe", False))
        self.desktop.set_dpi_context = Mock(return_value=-1)
        self.desktop.user = SimpleNamespace(IsIconic=Mock(return_value=False), ShowWindow=Mock(),
                                            GetForegroundWindow=lambda: self.desktop.front,
                                            GetAsyncKeyState=Mock(return_value=0))
        for name in ("bring_forward", "require_idle_input", "foreground"):
            method = getattr(scope["WindowsDesktop"], name)
            setattr(self.desktop, name, method.__get__(self.desktop))

    def raise_target(self, hwnd, **_):
        self.desktop.front = hwnd

    def front(self, *, paired=True, request=None):
        return self.call("window_front", self.req if request is None else request, paired)

    def test_raises_the_window_without_resizing(self):
        self.assertEqual(self.front(), {"front": True})
        self.force.assert_called_once_with(10, alt_tap=False)
        self.desktop.user.ShowWindow.assert_not_called()

    def test_restores_a_minimized_target_before_raising(self):
        self.desktop.user.IsIconic.return_value = True

        def raise_after_restore(hwnd, **_):
            self.desktop.user.ShowWindow.assert_called_once_with(hwnd, 9)
            self.raise_target(hwnd)

        self.force.side_effect = raise_after_restore
        self.assertEqual(self.front(), {"front": True})

    def test_held_mouse_button_or_modifier_refuses_before_raising(self):
        for held in (0x01, 0x10):
            with self.subTest(held=held):
                self.desktop.user.GetAsyncKeyState.side_effect = lambda key: 0x8000 if key == held else 0
                with self.assertRaisesRegex(Refused, "Release held mouse buttons or modifiers"):
                    self.front()
        self.force.assert_not_called()
        self.desktop.user.ShowWindow.assert_not_called()

    def test_a_foreground_failure_is_refused(self):
        self.force.side_effect = None
        self.force.return_value = True
        with self.assertRaisesRegex(Refused, "did not bring that window to the front"):
            self.front()
        self.force.assert_called_once_with(10, alt_tap=False)

    def test_rechecks_the_window_identity_after_raising(self):
        def replace(hwnd, **_):
            self.raise_target(hwnd)
            self.desktop.pids[hwnd] += 1

        self.force.side_effect = replace
        with self.assertRaisesRegex(Refused, "window has changed"):
            self.front()

    def test_a_different_handle_on_recheck_is_refused(self):
        self.guard.forward = Mock(side_effect=[10, 20])
        with self.assertRaisesRegex(Refused, "window changed"):
            self.front()

    def test_requires_a_scope_and_a_paired_bridge(self):
        with self.assertRaisesRegex(Refused, "need a scope"):
            self.front(request={"window": self.req["window"]})
        with self.assertRaisesRegex(Refused, "paired"):
            self.front(paired=False)
        self.force.assert_not_called()
        self.desktop.user.ShowWindow.assert_not_called()


class BridgeQuitCheck(unittest.TestCase):
    """The paired daemon can tell a bridge to exit; nothing else can."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="bridge-quit-")
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(self.server.close)
        tree = ast.parse(BRIDGE.read_text(encoding="utf-8"))
        nodes = [node for node in tree.body if getattr(node, "name", None) in ("serve_once", "main")]
        self.ops = Mock(return_value={"fake": True})
        self.sleep = Mock()
        self.scope = dict(
            socket=socket, json=json, Path=Path, traceback=traceback, print=Mock(),
            sys=SimpleNamespace(prefix=str(self.folder / "venv"), argv=["bridge.py"]),
            prove_windows=desktopwire.prove_windows, private_key=desktopwire.private_key,
            wire=desktopwire.wire, STATE={}, _reset_window_ops=Mock(), _WINDOW_OPS={},
            OPS={"ping": self.ops}, BRIDGE_VERSION="fake",
            ctypes=SimpleNamespace(windll=SimpleNamespace(shell32=SimpleNamespace(IsUserAnAdmin=lambda: 0))),
            comtypes=SimpleNamespace(CoInitialize=Mock()), time=SimpleNamespace(sleep=self.sleep))
        exec(compile(ast.Module(nodes, []), str(BRIDGE), "exec"), self.scope)

    def pair(self):
        path = self.folder / "voice-link.key"
        path.write_bytes(b"ab" * 32)
        path.chmod(0o600)
        return desktopwire.private_key(path)

    def daemon(self, key, lines, replies):
        """Accept one bridge, send `lines`, collect its answers until it closes."""
        def run():
            conn, _ = self.server.accept()
            with conn, conn.makefile("rwb") as stream:
                conn.settimeout(3)
                hello = desktopwire.wire.read_json(stream)
                if key is not None:
                    desktopwire.prove_daemon(stream, hello, key)
                for line in lines:
                    desktopwire.wire.send_json(stream, line)
                while answer := stream.readline():
                    replies.append(json.loads(answer))
                    if len(replies) == len(lines):
                        break

        worker = threading.Thread(target=run)
        worker.start()
        self.addCleanup(worker.join, 3)
        return worker

    def serve(self):
        return self.scope["serve_once"]("127.0.0.1", self.server.getsockname()[1])

    def test_a_paired_bridge_exits_when_the_daemon_says_quit(self):
        replies = []
        worker = self.daemon(self.pair(), [{"id": 1, "op": "ping"}, {"id": 0, "op": "quit"},
                                           {"id": 2, "op": "ping"}], replies)
        self.assertIs(self.serve(), True)
        self.server.close()
        worker.join(3)
        # The request before quit was served; nothing after it was.
        self.assertEqual(replies, [{"id": 1, "ok": True, "result": {"fake": True}}])
        self.ops.assert_called_once()

    def test_main_stops_redialing_after_quit(self):
        self.daemon(self.pair(), [{"id": 0, "op": "quit"}], [])
        self.scope["sys"].argv = ["bridge.py", "127.0.0.1", str(self.server.getsockname()[1])]
        # A bridge that went on to redial would hang on a listener nobody serves; fail instead.
        self.sleep.side_effect = AssertionError("the bridge went on to redial")
        self.scope["main"]()
        self.sleep.assert_not_called()

    def test_an_unpaired_bridge_does_not_take_quit(self):
        replies = []
        self.daemon(None, [{"id": 0, "op": "quit"}], replies)
        self.assertIs(self.serve(), False)
        self.assertEqual(len(replies), 1)
        self.assertFalse(replies[0]["ok"])
        self.assertIn("unknown op 'quit'", replies[0]["error"])


if __name__ == "__main__":
    unittest.main()
