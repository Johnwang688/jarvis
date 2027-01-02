"""The voice pop-up's v4 panel: negotiation, bounds, drawing, clicks and the double tap, with no real device."""

from contextlib import ExitStack, closing, contextmanager, nullcontext
from dataclasses import replace
import hashlib
import json
from pathlib import Path
from queue import Empty, Queue
import socket
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "v3"))

from jarvis.v3.voice import installation, link, wire  # noqa: E402
from jarvis.v4 import prefs  # noqa: E402
from voice_helper_check import FakeDevices  # noqa: E402
from voice_popup_check import FakeWin32  # noqa: E402
from windows import v3voice_client as client, v3voice_key as key, v3voice_main as main  # noqa: E402
from windows import v3voice_popup as popup, v3voice_render as drawing  # noqa: E402

OLD_FEATURES = ["audio", "playback", "talk_key", "popup", "level", "mute"]
# Every queued frame of the conversation below, as the daemon at 4d221b63 encoded it.
V3_CONVERSATION = "47db4e856f3743f602155664d7a5e97a5222850d4ec90dfea22e7d3f77d8cec2"
# Sizes of the states without rows at scale 1, as before the panel.
V3_SIZES = {"resting": (328, 38), "listening": (470, 77), "working": (470, 76), "speaking": (470, 95),
            "asking": (470, 115), "needs_click": (470, 115), "finished": (470, 76), "problem": (470, 76)}
JOBS = (("J1", "Refactor the practice parser", "running"), ("J2", "Pick a logo for the demo", "needs-you"),
        ("J3", "Nightly tidy of the sample folder", "failed"))
ASK = (("A1", "Send the draft summary to the practice thread and wait for its answer before going on"),)
ROWS = [{"id": i, "title": t, "state": s} for i, t, s in JOBS]
ASKS = [{"id": i, "summary": s} for i, s in ASK]


def until(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError("timed out")
        time.sleep(.002)


def conversation(link_module, features):
    """A v3 daemon's side of one exchange, as the bytes its writer would put on the wire."""
    left, right = socket.socketpair()
    with closing(left), closing(right):
        voice = link_module.VoiceLink(Mock(), port=0, key_path="/nonexistent")
        peer = link_module._Peer(left)
        voice._session = Mock()
        voice._deliver(peer, wire.HELLO, {"features": features, "canceller": True, "version": "3"}, 1.0)
        peer.on_event("state", state="listening")
        peer.on_event("heard", text="open the practice folder")
        peer.on_event("say", id="s1", text="Done.")
        peer.on_event("asking", id="c1", digest="d1", tool="demo", sentence="Example", expires_in=30)
        peer.on_event("notice", title="Finished", text="Two tests added.")
        peer.on_event("flush", n=7)
        peer.pong(b"12345678")
        writer = wire.FrameWriter(b"k" * 32, wire.DOWN)
        return b"".join(writer.encode(kind, payload) for kind, payload, *_ in peer._queue)


class Wire(unittest.TestCase):
    def test_v3_bytes_are_unchanged(self):
        for features in (OLD_FEATURES, [*OLD_FEATURES, "panel"]):
            with self.subTest(features=features):
                self.assertEqual(hashlib.sha256(conversation(link, features)).hexdigest(), V3_CONVERSATION)

    def test_unnegotiated_frames_are_refused_by_the_daemon(self):
        for offers, features in ((False, [*OLD_FEATURES, "panel"]), (True, OLD_FEATURES)):
            left, right = socket.socketpair()
            with self.subTest(offers=offers), closing(left), closing(right):
                voice = link.VoiceLink(Mock(), port=0, key_path="/nonexistent", panel=offers)
                peer = link._Peer(left)
                voice._session = session = Mock()
                voice._deliver(peer, wire.HELLO, {"features": features, "canceller": True, "version": "3"}, 1.0)
                self.assertFalse(peer.event("panel", wire.panel_fields(ROWS, ASKS)))
                self.assertEqual(len(peer._queue), 1)  # Only the mute notice.
                with self.assertRaises(wire.ProtocolError):
                    voice._deliver(peer, wire.ACTION, {"do": "open", "id": "J1"}, 2.0)
                session.action.assert_not_called()

    def test_actions_are_bounded(self):
        for value in ({"do": "approve", "id": "A1"}, {"do": "yes", "id": "A1"}, {"do": "open", "id": "a b"},
                      {"do": "open", "id": "x" * 65}, {"do": "open", "id": ""}, {"do": "open", "id": 4},
                      {"do": "open", "id": "J1", "decision": "approve"}, {"do": "open"}):
            with self.subTest(value=value), self.assertRaises(wire.ProtocolError):
                wire.decode_payload(wire.ACTION, json.dumps(value).encode())
        value = {"do": "stop", "id": "x" * 64}
        self.assertEqual(wire.decode_payload(wire.ACTION, wire.encode_payload(wire.ACTION, value)), value)

    def test_panel_bounds(self):
        many = [{"id": f"J{n}", "title": "t\ud800\u202e\n x" * 100, "state": "odd", "project": "p"} for n in range(9)]
        fields = wire.panel_fields([{"id": "bad id"}, "junk", *many], ASKS * 3)
        self.assertEqual([len(fields["jobs"]), len(fields["approvals"])], [3, 1])
        self.assertEqual(fields["jobs"][0]["id"], "J0")
        self.assertEqual(fields["jobs"][0]["state"], "unknown")
        self.assertLessEqual(len(fields["jobs"][0]["title"]), 60)
        self.assertNotIn("\u202e", fields["jobs"][0]["title"])
        for character in ("\U0001f600", '"', "\\"):
            worst = wire.panel_fields([{"id": "x" * 64, "title": character * 200, "state": "needs-you"}] * 3,
                                      [{"id": "y" * 64, "summary": character * 500}], character * 99)
            self.assertLessEqual(len(wire.encode_event("panel", **worst)), wire.MAX_CONTROL)
        good = {"kind": "panel", **wire.panel_fields(ROWS, ASKS)}
        row, ask = good["jobs"][0], good["approvals"][0]
        for bad in ({**good, "jobs": [row] * 4}, {**good, "approvals": [ask] * 2}, {**good, "extra": "x"},
                    {**good, "jobs": [{**row, "title": "x" * 61}]}, {**good, "jobs": [{**row, "state": "odd"}]},
                    {**good, "jobs": [{**row, "id": "a/b"}]}, {**good, "approvals": [{**ask, "approve": "x"}]},
                    {**good, "approvals": [{**ask, "summary": "x" * 161}]}, {**good, "hint": "x" * 49}, {**good, "hint": None}, {"kind": "panel", "jobs": []}):
            with self.subTest(bad=bad), self.assertRaises(wire.ProtocolError):
                wire.decode_payload(wire.EVENT, json.dumps(bad).encode())


class Session:
    def __init__(self, on_event, on_audio):
        self.actions, self.on_event = Queue(), on_event

    def start(self):
        pass

    def stop(self):
        pass

    def action(self, do, ident):
        self.actions.put((do, ident))


class Loopback(unittest.TestCase):
    def pair(self, panel):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "voice.key"
        path.write_bytes(b"2b" * 32)
        path.chmod(0o600)
        sessions, events = [], []
        voice = link.VoiceLink(lambda **callbacks: sessions.append(Session(**callbacks)) or sessions[-1],
                               port=0, key_path=path, panel=panel)
        self.assertTrue(voice.start())
        self.addCleanup(voice.close)

        def connect():
            helper = client.Client("127.0.0.1", voice.port, path, canceller=False, on_connect=Mock(),
                                   on_disconnect=Mock(), on_event=events.append, on_audio=Mock(), on_state=Mock())
            thread = threading.Thread(target=helper.run)
            thread.start()
            self.addCleanup(thread.join, 5)
            self.addCleanup(helper.close)
            return helper
        return voice, connect, sessions, events

    def panels(self, events):
        return [event for event in events if event["kind"] == "panel"]

    def test_panel_down_and_action_up(self):
        voice, connect, sessions, events = self.pair(True)
        voice.on_event("panel", jobs=ROWS, approvals=ASKS)  # Before any helper: kept.
        helper = connect()
        until(lambda: self.panels(events))
        self.assertEqual(self.panels(events)[0]["jobs"], ROWS)
        self.assertLess([e["kind"] for e in events].index("panel_supported"),
                        [e["kind"] for e in events].index("panel"))
        self.assertTrue(helper.send(wire.ACTION, {"do": "withdraw", "id": "A1"}))
        self.assertEqual(sessions[0].actions.get(timeout=5), ("withdraw", "A1"))
        voice.on_event("panel", jobs=ROWS, approvals=ASKS)  # The same rows are not sent twice.
        sessions[0].on_event("panel", jobs=ROWS[:1], approvals=[])  # A session may publish too.
        until(lambda: len(self.panels(events)) == 2)
        self.assertEqual(len(self.panels(events)[1]["jobs"]), 1)
        helper.close()
        connect()  # A later helper gets the newest rows.
        until(lambda: len(self.panels(events)) == 3)
        self.assertEqual(self.panels(events)[2], self.panels(events)[1])
        sessions[0].on_event("panel", jobs=[], approvals=[])  # A replaced session is ignored.
        sessions[1].on_event("state", state="listening")
        until(lambda: events[-1]["kind"] == "state")
        self.assertEqual(len(self.panels(events)), 3)

    def test_rows_published_while_a_helper_connects_end_on_the_newest(self):
        voice, connect, _, events = self.pair(True)
        done = threading.Event()

        def publish():
            count = 0
            while not done.is_set() and count < 200:
                voice.on_event("panel", jobs=ROWS[:1 + count % 3], approvals=[])
                count += 1
                done.wait(.002)
            voice.on_event("panel", jobs=[], approvals=ASKS)
        thread = threading.Thread(target=publish)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(done.set)
        connect()  # The helper raises on any panel that overtakes the notice.
        until(lambda: self.panels(events))
        done.set()
        thread.join(5)
        until(lambda: self.panels(events)[-1]["approvals"] == ASKS)

    def test_a_closed_link_keeps_no_rows(self):
        voice, connect, _, events = self.pair(True)
        voice.close()
        voice.on_event("panel", jobs=ROWS, approvals=ASKS)
        self.assertTrue(voice.start())
        connect()
        until(lambda: any(event["kind"] == "panel_supported" for event in events))
        self.assertEqual(self.panels(events), [])

    def test_without_panel_nothing_new_is_sent_or_accepted(self):
        voice, connect, sessions, events = self.pair(False)
        voice.on_event("panel", jobs=ROWS, approvals=ASKS)
        helper = connect()
        until(lambda: sessions and events)
        sessions[0].on_event("panel", jobs=ROWS, approvals=ASKS)
        sessions[0].on_event("state", state="listening")
        until(lambda: events[-1]["kind"] == "state")
        self.assertEqual([event["kind"] for event in events], ["mute_supported", "state"])
        self.assertFalse(helper.send(wire.ACTION, {"do": "open", "id": "hud"}))

    def test_the_helper_refuses_an_unannounced_panel(self):
        helper = client.Client.__new__(client.Client)
        helper._stop, helper._changed = threading.Event(), threading.Condition()
        helper._panel_supported, helper._pings, helper._event = False, {}, Mock()
        value = {"kind": "panel", **wire.panel_fields(ROWS, [])}
        frames = SimpleNamespace(read=Mock(return_value=(wire.EVENT, value)))
        reader = SimpleNamespace(deadline=time.monotonic() + 5)
        with self.assertRaises(client.wire.ProtocolError):
            helper._read(reader, frames)
        helper._event.assert_not_called()


class Leaving(unittest.TestCase):
    """A helper that v4 started ends with its use: without a link, or when a newer voice session finds it."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.key = Path(folder.name) / "voice-link.key"
        self.key.write_bytes(b"2b" * 32)
        self.key.chmod(0o600)
        self.sessions = []

    def link(self, panel=True, port=0, talk_key=None):
        voice = link.VoiceLink(lambda **callbacks: self.sessions.append(Session(**callbacks)) or self.sessions[-1],
                               port=port, key_path=self.key, panel=panel, talk_key=talk_key)
        self.assertTrue(voice.start())
        self.addCleanup(voice.close)
        return voice

    def helper(self, port, v4=True, age=0):
        """A running client that quits when it is told to, as the helper does, and what it saw."""
        seen = SimpleNamespace(events=[], connects=[], lost=[], ended=None)

        def event(value):
            seen.events.append(value["kind"])
            if value["kind"] == "quit":
                seen.client.close()

        def run():
            seen.client.run()
            seen.ended = time.monotonic()

        with patch.object(client, "_BEGAN", time.monotonic() - age):
            seen.client = client.Client("127.0.0.1", port, self.key, canceller=False,
                                        on_connect=lambda: seen.connects.append(time.monotonic()),
                                        on_disconnect=lambda _dropped: seen.lost.append(time.monotonic()),
                                        on_event=event, on_audio=Mock(), on_state=Mock(), v4=v4)
        thread = threading.Thread(target=run)
        thread.start()
        self.addCleanup(thread.join, 8)
        self.addCleanup(seen.client.close)
        return seen

    def closed_port(self):
        with closing(socket.socket()) as probe:
            probe.bind(("127.0.0.1", 0))
            return probe.getsockname()[1]

    def test_without_a_link_it_gives_up(self):
        began = time.monotonic()
        with patch.object(client, "GIVE_UP_S", .7):
            v4, v3 = self.helper(self.closed_port()), self.helper(self.closed_port(), v4=False)
            until(lambda: v4.ended)
            self.assertTrue(.6 < v4.ended - began < 1.5)
            time.sleep(.5)
            self.assertIsNone(v3.ended)
        self.assertEqual(v4.connects, [])

    def test_after_a_loss_it_gives_up_too_even_when_it_was_not_told(self):
        voice = self.link()
        with patch.object(client, "GIVE_UP_S", .7):
            helper = self.helper(voice.port, v4=False)
            until(lambda: "panel_supported" in helper.events)
            voice.close()
            until(lambda: helper.ended)
            self.assertEqual(len(helper.lost), 1)
            self.assertTrue(.6 < helper.ended - helper.lost[0] < 1.5)

    def test_a_helper_from_an_earlier_session_is_told_to_quit(self):
        for known in (True, False):     # it had a link before, or it started late and never had one
            with self.subTest(known=known):
                if known:
                    old = self.link()
                    port, leftover = old.port, self.helper(old.port)
                    until(lambda: "panel_supported" in leftover.events)
                    old.close()
                else:
                    port = self.closed_port()
                    leftover = self.helper(port)
                    time.sleep(.05)
                self.sessions.clear()
                voice = self.link(port=port)
                until(lambda: leftover.ended)
                self.assertEqual((leftover.events[-1], self.sessions), ("quit", []))
                self.assertFalse(voice.status()["connected"])
                ours = self.helper(port)
                until(lambda: "panel_supported" in ours.events)
                self.assertEqual(len(self.sessions), 1)

    def test_a_leftover_does_not_take_the_place_of_this_sessions_helper(self):
        voice = self.link()
        ours = self.helper(voice.port)
        until(lambda: "panel_supported" in ours.events)
        leftover = self.helper(voice.port, age=60)
        until(lambda: leftover.ended)
        self.assertEqual((ours.lost, len(self.sessions)), ([], 1))
        self.assertTrue(voice.status()["connected"])

    def test_this_sessions_helper_may_come_back_whatever_its_clock_did(self):
        voice = self.link()
        ours = self.helper(voice.port)
        until(lambda: "panel_supported" in ours.events)
        ours.client._born -= 9000       # the PC slept, and this side's clock did not
        client._interrupt(ours.client._sock)
        until(lambda: len(ours.connects) == 2 and ours.events.count("panel_supported") == 2)
        self.assertNotIn("quit", ours.events)

    def test_v3_says_and_accepts_what_it_always_did(self):
        voice = self.link(panel=False)
        helper = self.helper(voice.port, v4=False, age=60)
        until(lambda: self.sessions and "mute_supported" in helper.events)
        self.assertEqual(json.loads(helper.client._hello()).keys(), {"features", "canceller", "version"})

    def test_a_new_helper_waits_for_an_old_one_to_leave(self):
        for word, tries, ran in ((["--v4"], 3, 1), ([], 1, 0)):
            with self.subTest(word=word):
                taken, made = [], Mock()
                made.return_value.run.return_value = 0

                @contextmanager
                def mutex(_port):
                    taken.append(1)
                    yield len(taken) == 3

                self.assertEqual(main.main(["127.0.0.1", "8421", str(self.key), *word], mutex=mutex,
                                           make_helper=made), 0)
                self.assertEqual((len(taken), made.call_count), (tries, ran))

    def test_it_does_not_wait_for_ever(self):
        with patch.object(client, "GIVE_UP_S", 0), patch.object(main, "_LEAVING_S", .3):
            began = time.monotonic()
            self.assertEqual(main.main(["127.0.0.1", "8421", str(self.key), "--v4"],
                                       mutex=lambda _port: nullcontext(False), make_helper=Mock()), 0)
            self.assertTrue(.2 < time.monotonic() - began < 1.5)

    def launched(self, voice):
        """What this link starts on the PC: the helper's own arguments."""
        folder = self.key.parent
        (folder / "venv" / "Scripts").mkdir(parents=True, exist_ok=True)
        for name in ("venv/Scripts/pythonw.exe", "run-jarvis-voice.cmd", "interop"):
            (folder / name).touch()
        with ExitStack() as stack:
            for name, value in (("_bridge", lambda: folder), ("_paired", lambda _bridge: True),
                                ("_convert", lambda _flag, path: str(path)),
                                ("WSL_INTEROP_SOCKET", folder / "interop")):
                stack.enter_context(patch.object(installation, name, value))
            stack.enter_context(patch.object(Path, "is_socket", lambda _path: True))
            popen = stack.enter_context(patch.object(installation.subprocess, "Popen"))
            popen.return_value.poll.return_value = None
            self.assertTrue(voice.launch_helper())
        argv = popen.call_args.args[0]
        self.assertTrue(argv[1].endswith("v3voice_main.py"))
        return argv[2:]

    def start_on_pc(self, argv):
        """Run the helper as the PC would, with these arguments and no real device."""
        seen = SimpleNamespace(helper=None, ended=None, made_key=Mock())

        def make(*args, **options):
            seen.helper = main.Helper(*args, **options, devices=FakeDevices(), make_canceller=lambda: None,
                                      make_key=seen.made_key, make_popup=lambda **_: Shown())
            seen.helper._popup.close = Mock()
            return seen.helper

        def run():
            main.main(argv, mutex=lambda _port: nullcontext(True), make_helper=make)
            seen.ended = time.monotonic()

        thread = threading.Thread(target=run)
        thread.start()
        self.addCleanup(thread.join, 8)
        self.addCleanup(lambda: seen.helper._client.close())
        until(lambda: seen.helper)
        return seen

    def test_a_helper_knows_whose_it_is_from_its_launch_on_any_port(self):
        port = self.closed_port()
        ours, v3 = self.link(port=port), self.link(panel=False)
        said, v3_said = self.launched(ours), self.launched(v3)
        self.assertEqual(v3_said, ["127.0.0.1", str(v3.port), str(self.key)])
        ours.close()
        v3.close()
        with patch.object(client, "GIVE_UP_S", 1):
            lonely, v3s = self.start_on_pc(said), self.start_on_pc(v3_said)     # each misses its link
            until(lambda: lonely.ended, 4)
            self.assertIsNone(v3s.ended)

    def test_the_talk_key_he_chose_reaches_the_helper(self):
        self.addCleanup(drawing.name_talk_key, "Right Ctrl")
        voice = self.link(port=self.closed_port(), talk_key="right-alt")
        said = self.launched(voice)
        self.assertEqual(said[-2:], ["--talk-key", "right-alt"])
        voice.close()
        with patch.object(client, "GIVE_UP_S", 1):
            seen = self.start_on_pc(said)
            self.assertEqual(seen.made_key.call_args.kwargs["talk"], key.RIGHT_ALT)
            self.assertIn("Right Alt", drawing.RESTING_TEXT)
            self.assertIn("Right Alt", drawing.MIC_OFF_TEXT)
            until(lambda: seen.ended, 4)

    def test_the_helper_takes_the_two_left_keys(self):
        self.addCleanup(drawing.name_talk_key, "Right Ctrl")
        voice = self.link(port=self.closed_port(), talk_key="left-ctrl-alt")
        said = self.launched(voice)
        voice.close()
        with patch.object(client, "GIVE_UP_S", 1):
            seen = self.start_on_pc(said)
            self.assertEqual(seen.made_key.call_args.kwargs["talk"], key.LEFT_BOTH)
            self.assertEqual(seen.made_key.call_args.kwargs["on_forget"], seen.helper._forget_key)
            self.assertIn("left Ctrl+Alt", drawing.RESTING_TEXT)
            until(lambda: seen.ended, 4)

    def test_both_sides_know_the_same_talk_keys(self):
        self.assertEqual({name: label for name, (_, label) in key.KEYS.items()}, prefs.TALK_KEYS)

    def test_a_helper_that_missed_its_session_makes_way_for_the_next_ones_on_any_port(self):
        port = self.closed_port()
        first = self.link(port=port)
        argv = self.launched(first)
        first.close()
        leftover = self.start_on_pc(argv)
        time.sleep(.05)
        voice = self.link(port=port)
        until(lambda: leftover.ended)
        self.assertEqual(self.sessions, [])
        self.assertFalse(voice.status()["connected"])

    def test_the_microphone_closes_with_the_link(self):
        voice, devices = self.link(), FakeDevices()
        with patch.object(client, "GIVE_UP_S", .7), patch.object(client, "_BEGAN", time.monotonic()):
            helper = main.Helper("127.0.0.1", voice.port, self.key, logger=Mock(), devices=devices,
                                 make_canceller=lambda: None, make_key=Mock(), make_popup=lambda **_: Shown(), v4=True)
            helper._popup.close = Mock()
            thread = threading.Thread(target=helper.run)
            thread.start()
            self.addCleanup(thread.join, 8)
            self.addCleanup(helper._client.close)
            until(lambda: devices.opened[0])
            voice.close()
            until(lambda: devices.closed[0] == devices.opened[0], .6)
            self.assertTrue(thread.is_alive())
            thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(devices.opened, devices.closed)

    def test_only_v3_opens_the_codex_app(self):
        for v4 in (False, True):
            checked = threading.Event()
            helper = main.Helper("127.0.0.1", 9, self.key, logger=Mock(), devices=FakeDevices(), make_canceller=lambda: None,
                                 make_client=Mock(), make_key=Mock(), make_popup=lambda **_: SimpleNamespace(close=Mock()),
                                 codex_running=lambda: checked.set() or True, v4=v4)
            with self.subTest(v4=v4), patch.object(main.sys, "platform", "win32"):
                helper._client.run.side_effect = lambda: checked.wait(.3 if v4 else 2)
                helper.run()
                self.assertEqual(checked.is_set(), not v4)


class Draw(unittest.TestCase):
    STATES = {state.kind: state for state in popup._sample_states()}

    def test_without_rows_nothing_changes_size(self):
        for kind, expected in V3_SIZES.items():
            self.assertEqual(drawing.size(self.STATES[kind]), expected, kind)

    def test_rows_and_every_button(self):
        for kind in ("resting", "listening", "working", "speaking", "finished", "problem"):
            for scale in (1, 1.5):
                for count in range(4):
                    for asks in ((), ASK):
                        with self.subTest(kind=kind, scale=scale, jobs=count, asks=len(asks)):
                            self.check(replace(self.STATES[kind], jobs=JOBS[:count], asks=asks), scale)

    def check(self, state, scale):
        image = drawing.render(state, scale=scale)
        self.assertEqual(image.size, drawing.size(state, scale=scale))
        plain = drawing.size(replace(state, jobs=(), asks=()), scale=scale)
        layout = drawing._layout(state, scale, 470, ())
        if not (state.jobs or state.asks):
            self.assertEqual(image.size, plain)
        else:
            self.assertGreater(image.size[1], plain[1])
        expected = {("open", job[0]) for job in state.jobs} | {("open", a[0]) for a in state.asks}
        expected |= {("withdraw", a[0]) for a in state.asks}
        expected |= {("stop", job[0]) for job in state.jobs if job[2] != "failed"}
        self.assertEqual({action for action, _ in layout.panel_hits}, expected)
        boxes = [box for _, box in layout.panel_hits + layout.mute_buttons]
        for index, (left, top, right, bottom) in enumerate(boxes):
            self.assertTrue(0 <= left < right <= image.width and 0 <= top < bottom <= image.height)
            for other in boxes[index + 1:]:
                self.assertFalse(left < other[2] and other[0] < right and top < other[3] and other[1] < bottom)
        for action, (left, top, right, bottom) in layout.panel_hits:
            for x, y in ((left, top), (right - 1, bottom - 1), ((left + right) // 2, (top + bottom) // 2)):
                self.assertEqual(drawing.hit_test(state, x, y, scale=scale), action)

    def test_approval_cards_show_no_rows(self):
        for kind in drawing.APPROVALS:
            state = replace(self.STATES[kind], jobs=JOBS, asks=ASK)
            self.assertEqual(drawing.render(state).tobytes(), drawing.render(self.STATES[kind]).tobytes())


class Clicks(unittest.TestCase):
    def setUp(self):
        self.fake, self.asked = FakeWin32(), Queue()
        self.window = popup.Popup(win32=self.fake)
        self.window.on_action = lambda *action: self.asked.put(action)
        self.addCleanup(self.window.close)
        self.state = replace(Draw.STATES["resting"], jobs=JOBS, asks=ASK)
        self.show(self.state)

    def show(self, state):
        self.window.set(state)
        self.fake.until("paint")
        self.fake.sync()

    def point(self, action):
        _, position, scale = self.window._shown[0]
        boxes = dict(drawing._layout(self.window._shown[1], scale, 470, ()).panel_hits)
        left, top, right, bottom = boxes[action]
        return position[0] + (left + right) // 2, position[1] + (top + bottom) // 2

    def click(self, down, up=None, flags=0):
        self.fake.mouse((flags, popup.WM_LBUTTONDOWN, *down), (flags, popup.WM_LBUTTONUP, *(up or down)))
        self.fake.sync()

    def test_physical_clicks_only(self):
        for action in (("open", "A1"), ("withdraw", "A1"), ("open", "J2"), ("stop", "J1")):
            self.click(self.point(action))
            self.assertEqual(self.asked.get(timeout=2), action)
        self.click(self.point(("stop", "J1")), flags=popup.LLMHF_INJECTED)
        self.click(self.point(("stop", "J1")), up=self.point(("open", "J2")))
        self.assertTrue(self.asked.empty())
        # A button is a button and the rest of the panel still drags.
        self.assertEqual(self.fake.hit_test(self.point(("stop", "J1"))), popup.HTCLIENT)

    def test_a_lock_or_sleep_is_told_once_and_only_to_v4(self):
        class Windows(FakeWin32):
            asked = gone = False

            def watch_away(self):
                self.asked = True

            def take_away(self):
                gone, self.gone = self.gone, False
                return gone

        told, fake, old = Queue(), Windows(), Windows()
        window, plain = popup.Popup(on_away=lambda: told.put("away"), win32=fake), popup.Popup(win32=old)
        self.addCleanup(window.close)
        self.addCleanup(plain.close)
        for one in (fake, old):
            one.sync()
            one.gone = True
            one.sync()
            one.sync()
        self.assertEqual((told.get(timeout=2), told.empty()), ("away", True))
        self.assertEqual((fake.asked, old.asked, fake.gone, old.gone), (True, False, False, True))

    def test_a_row_that_moved_under_the_press_is_not_clicked(self):
        point = self.point(("stop", "J1"))
        self.fake.mouse((0, popup.WM_LBUTTONDOWN, *point))
        self.fake.sync()
        self.show(replace(self.state, jobs=JOBS[1:]))
        self.fake.mouse((0, popup.WM_LBUTTONUP, *point))
        self.fake.sync()
        self.assertTrue(self.asked.empty())


class Tap(unittest.TestCase):
    def run_keys(self, *events):
        keys, doubles = [], []
        hold = key.Hold(keys.append, lambda: doubles.append(len(keys)))
        for code, down, at in events:
            hold.event(code, down, at)
        return keys, len(doubles)

    def tap(self, start, length=.1, code=key.RIGHT_CTRL):
        return (code, True, start), (code, False, start + length)

    def test_double_tap(self):
        keys, doubles = self.run_keys(*self.tap(0), *self.tap(.3))
        self.assertEqual((keys, doubles), ([True, False, True, False], 1))  # The talk key itself is untouched.
        self.assertEqual(self.run_keys(*self.tap(0), *self.tap(.39, .24))[1], 1)
        self.assertEqual(self.run_keys(*self.tap(0), *self.tap(.3), *self.tap(.6))[1], 1)

    def test_what_is_not_a_double_tap(self):
        other = 0x41
        for name, events in {
            "single": self.tap(0),
            "slow": (*self.tap(0), *self.tap(.41)),
            "held first": (*self.tap(0, .26), *self.tap(.3)),
            "held second": (*self.tap(0), *self.tap(.3, 2)),
            "typing between": (*self.tap(0), *self.tap(.15, .05, other), *self.tap(.3)),
            "shortcut": (*self.tap(0), (key.RIGHT_CTRL, True, .3), (other, True, .32), (other, False, .34),
                         (key.RIGHT_CTRL, False, .36)),
            "after another key": ((other, True, 0), *self.tap(.1), *self.tap(.3), (other, False, .5)),
        }.items():
            with self.subTest(name):
                self.assertEqual(self.run_keys(*events)[1], 0)

    def test_a_hold_still_talks_at_once(self):
        keys = []
        hold = key.Hold(keys.append, Mock())
        hold.event(key.RIGHT_CTRL, True, 0)
        self.assertEqual(keys, [True])


class Shown:
    def __init__(self, **callbacks):
        self.states = []

    def set(self, state, **_):
        self.states.append(state)

    def notice(self, state):
        pass


class Helper(unittest.TestCase):
    def setUp(self):
        self.transport, self.keys = Mock(), Mock()
        self.helper = main.Helper("127.0.0.1", 1, None, logger=Mock(), devices=Mock(), make_canceller=lambda: None,
                                  make_client=Mock(return_value=self.transport), make_key=self.keys,
                                  make_popup=Shown)
        self.helper._connected = True
        self.shown = self.helper._popup.states

    def panel(self, jobs=(), approvals=()):
        self.helper._event({"kind": "panel", **wire.panel_fields(list(jobs), list(approvals))})
        return self.shown[-1]

    def test_the_panel_keeps_the_pop_up_up(self):
        state = self.panel(ROWS[:1])
        self.assertEqual((state.kind, state.line, state.jobs), ("resting", drawing.RESTING_TEXT, JOBS[:1]))
        self.assertEqual(self.helper._display.kind, "hidden")
        self.assertEqual(self.panel(approvals=ASKS).kind, "resting")
        for quiet in ("finished", "failed", "stopped", "unknown"):
            self.assertEqual(self.panel([{**ROWS[0], "state": quiet}]).kind, "hidden", quiet)
        self.assertEqual(self.panel().kind, "hidden")
        self.panel(ROWS)
        self.helper._event({"kind": "state", "state": "hidden"})
        self.helper._event({"kind": "state", "state": "working"})
        self.assertEqual((self.shown[-1].kind, len(self.shown[-1].jobs)), ("working", 3))
        self.helper._pump_stop, self.helper._pump = threading.Event(), SimpleNamespace(ident=None)
        self.helper._capture, self.helper._playback = Mock(corrections=(0, 0), dropped_frames=0), Mock()
        self.helper._disconnect()
        self.assertEqual((self.shown[-1].kind, self.shown[-1].jobs, self.shown[-1].asks), ("hidden", (), ()))

    def test_a_hold_that_became_a_shortcut_is_called_off_before_it_ends(self):
        self.helper._on_key(True)
        self.helper._client.reset_mock()
        self.helper._forget_key()
        self.assertEqual(self.helper._client.mock_calls,
                         [call.discard_capture(), call.send(wire.ACTION, {"do": "forget", "id": "key"}),
                          call.send(wire.KEY, False)])

    def test_a_hint_replaces_only_the_wake_word_line(self):
        self.helper._event({"kind": "state", "state": "resting"})
        self.assertEqual(self.shown[-1].line, drawing.RESTING_TEXT)
        self.helper._event({"kind": "panel", **wire.panel_fields(hint="Hold Right Ctrl to talk")})
        self.assertEqual((self.shown[-1].kind, self.shown[-1].line), ("resting", "Hold Right Ctrl to talk"))
        self.helper._event({"kind": "state", "state": "resting"})
        self.assertEqual(self.shown[-1].line, "Hold Right Ctrl to talk")
        self.helper._event({"kind": "partial", "text": "Open the"})
        self.assertNotIn("Hold", self.shown[-1].line)
        self.helper._event({"kind": "state", "state": "resting"})
        self.helper._event({"kind": "panel", **wire.panel_fields()})
        self.assertEqual(self.shown[-1].line, drawing.RESTING_TEXT)

    def test_rows_leave_an_approval_card_alone(self):
        self.helper._event({"kind": "asking", "id": "c", "digest": "d", "sentence": "Example", "expires_in": 30})
        count = len(self.shown)
        self.helper._event({"kind": "panel", **wire.panel_fields(ROWS, [])})
        self.assertEqual(len(self.shown), count)

    def test_buttons_and_double_tap_send_actions(self):
        self.helper._popup.on_action("stop", "J1")
        self.keys.call_args.kwargs["on_double"]()
        self.assertEqual([call.args for call in self.transport.send.call_args_list],
                         [(client.wire.ACTION, {"do": "stop", "id": "J1"}),
                          (client.wire.ACTION, {"do": "open", "id": "hud"})])


class Focus(unittest.TestCase):
    def test_no_code_takes_the_focus(self):
        for path in (ROOT / "windows").glob("v3voice_*.py"):
            text = path.read_text(encoding="utf-8")
            for name in ("SetForegroundWindow", "SetFocus", "SetActiveWindow", "BringWindowToTop",
                         "SwitchToThisWindow", "AttachThreadInput"):
                self.assertNotIn(name, text, path.name)
        self.assertEqual(popup._WINDOW_STYLE, 0x00080000 | 0x00000008 | 0x08000000 | 0x00000080)


if __name__ == "__main__":
    unittest.main()
