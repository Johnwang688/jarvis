"""Exercise the v3 voice pop-up with Pillow and a fake message pump only."""

import ast
from colorsys import rgb_to_hsv
from contextlib import closing
import ctypes
from dataclasses import replace
import os
from pathlib import Path
from queue import Empty, Queue
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
from time import monotonic_ns
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageChops

from windows import v3voice_popup as popup, v3voice_render as drawing
from windows.v3voice_problems import MICROPHONE, PROBLEMS, UNKNOWN


ROOT = Path(__file__).resolve().parents[2]
SAMPLES = {state.kind: state for state in popup._sample_states()}


def hues(image):
    """Allow ±18° for red and 28–57° for amber, excluding dim/desaturated pixels."""
    colors = set()
    for r, g, b, alpha in struct.iter_unpack("4B", image.tobytes()):
        if alpha < 215:
            continue
        hue, saturation, value = rgb_to_hsv(r / 255, g / 255, b / 255)
        if saturation < .26 or value < .35:
            continue
        angle = hue * 360
        if angle < 18 or angle > 342:
            colors.add("red")
        elif 28 <= angle <= 57:
            colors.add("amber")
        elif 175 <= angle <= 215:
            colors.add("cyan")
    return colors


class Render(unittest.TestCase):
    def test_every_state_at_three_dpi_scales(self):
        for state in SAMPLES.values():
            for scale in (1, 1.5, 2):
                with self.subTest(kind=state.kind, scale=scale):
                    image = drawing.render(state, scale=scale)
                    width, height = image.size
                    self.assertEqual(image.mode, "RGBA")
                    self.assertEqual(image.size, drawing.size(state, scale=scale))
                    alpha = image.getchannel("A")
                    self.assertTrue(all(alpha.getpixel((x, y)) == 0
                                        for x in (0, width - 1) for y in (0, height - 1)))
                    if state.kind == "hidden":
                        self.assertIsNone(alpha.getbbox())
                    else:
                        self.assertGreater(alpha.getpixel((width // 2, height // 2)), 190)

    def test_expected_hue_in_panel_and_orb(self):
        for state in SAMPLES.values():
            with self.subTest(kind=state.kind):
                image = drawing.render(state)
                colors = hues(image)
                expected = {"amber"} if state.kind in drawing.APPROVALS else (
                    {"red"} if state.kind == "problem" else set())
                self.assertEqual(colors & {"red", "amber"}, expected)
                if state.kind != "hidden":
                    x, y, diameter = drawing._layout(state, 1, 470, ()).orb
                    orb = image.crop((x, y, x + diameter, y + diameter))
                    self.assertIn(next(iter(expected), "cyan"), hues(orb))

    def test_ring_rotation_wave_level_and_resting_pill(self):
        state = SAMPLES["listening"]
        still = drawing.render(state)
        moved = drawing.render(replace(state, t=1.2))
        x, y, diameter = drawing._layout(state, 1, 470, ()).orb
        ring_box = x, y, x + diameter, y + diameter
        self.assertNotEqual(still.crop(ring_box).tobytes(), moved.crop(ring_box).tobytes())
        quiet = drawing.render(replace(state, level=0))
        wave_box = 319, 12, 372, 58
        self.assertNotEqual(still.crop(wave_box).tobytes(), quiet.crop(wave_box).tobytes())
        pill = SAMPLES["resting"]
        self.assertEqual(drawing.size(pill), (328, 38))
        self.assertEqual(drawing._layout(pill, 1, 470, ()).orb[2], 22)
        self.assertEqual(drawing._layout(SAMPLES["hidden"], 1, 470, ()).orb[2], 0)

    def test_long_line_wraps_and_stays_inside_its_column(self):
        state = drawing.PopupState("listening", line="\u202e\0" + "a long phrase " * 1000)
        layout = drawing._layout(state, 2, 470, ())
        self.assertEqual(len(layout.lines), 2)
        self.assertTrue(layout.lines[-1].endswith("…"))
        self.assertNotIn("\u202e", "".join(layout.lines))
        self.assertNotIn("\0", "".join(layout.lines))
        image = drawing.render(state, scale=2).convert("RGB")
        # Retain the geometry but remove only the two lines to locate their ink.
        with patch.object(drawing, "_layout", return_value=replace(layout, lines=())):
            blank = drawing.render(state, scale=2).convert("RGB")
        left, top, right, bottom = ImageChops.difference(image, blank).getbbox()
        self.assertGreaterEqual(left, 71 * 2 - 2)
        self.assertLessEqual(right, (470 - 15 - 51 - 12) * 2)
        self.assertGreater(top, layout.body[1] * 2 + 13 * 2)
        self.assertLess(bottom, image.height - 10)
        fallback = drawing.render(state, font_paths=("example.invalid/missing-font.ttf",))
        self.assertEqual(fallback.size, drawing.size(state))

    def test_longest_problem_hint_fits_and_is_drawn_at_each_scale(self):
        state = drawing.state_from_event(drawing.PopupState(), {"kind": "error", "reason": "brain_api_key_env"})
        self.assertEqual(state.sub, "Voice uses your Claude sign-in. Remove the key and restart the agent.")
        for scale in (1, 1.5, 2):
            with self.subTest(scale=scale):
                layout = drawing._layout(state, scale, 470, ())
                self.assertEqual(" ".join(layout.sub), state.sub)
                self.assertEqual(len(layout.sub), 2)
                image = drawing.render(state, scale=scale).convert("RGB")
                with patch.object(drawing, "_layout", return_value=replace(layout, sub=())):
                    blank = drawing.render(state, scale=scale).convert("RGB")
                left, top, right, bottom = ImageChops.difference(image, blank).getbbox()
                self.assertGreaterEqual(left, round(71 * scale) - 1)
                self.assertGreaterEqual(top, round((layout.body[1] + 18 + 19 * len(layout.lines)) * scale))
                self.assertLessEqual(right, round((470 - 15) * scale))
                self.assertLess(bottom, image.height - round(10 * scale))

    def test_layout_limits_combining_marks_and_replaces_missing_glyphs(self):
        line = "A" + "\u0301" * 25 + "\U0010ffff" + "B" + "\u0301" * 3
        state = replace(SAMPLES["asking"], line=line)
        layout = drawing._layout(state, 2, 470, ("DejaVuSans.ttf",))
        self.assertEqual(layout.lines, ("A\u0301\u0301 B\u0301\u0301",))

    def test_text_ink_is_clipped_to_its_block_after_downsampling(self):
        state = replace(SAMPLES["asking"], line="A")
        scale = 1.5
        layout = drawing._layout(state, scale, 470, ())
        self.assertEqual(len(layout.lines), 1)
        with patch.object(drawing, "_layout", return_value=replace(layout, lines=())):
            blank = drawing.render(state, scale=scale).convert("RGB")
        # Give the renderer deliberately oversized ink even after layout.
        line = "A" + "\u0301" * 25 + "A" * 100
        with patch.object(drawing, "_layout", return_value=replace(layout, lines=(line,))):
            frame = drawing.render(state, scale=scale).convert("RGB")
        left, top, right, bottom = ImageChops.difference(blank, frame).getbbox()
        x, y = layout.body
        self.assertGreaterEqual(left, round(x * scale))
        self.assertGreaterEqual(top, round((y + 15) * scale))
        self.assertLessEqual(right, round((x + layout.body_width) * scale))
        self.assertLessEqual(bottom, round((y + 34) * scale))

    def test_button_centers_edges_and_neighbors_match_ink(self):
        state = SAMPLES["asking"]
        for scale in (1, 1.5, 2):
            with self.subTest(scale=scale):
                width = 436
                image = drawing.render(state, scale=scale, width=width)
                no_buttons = replace(state, buttons=False)
                layout = drawing._layout(state, scale, width, ())
                with patch.object(drawing, "_layout", return_value=replace(layout, buttons=())):
                    bare = drawing.render(state, scale=scale, width=width)
                for action, (left, top, right, bottom) in layout.buttons:
                    with self.subTest(action=action):
                        x, y = (left + right) // 2, (top + bottom) // 2
                        # Midpoints exercise all four edges away from the rounded corners.
                        for point in ((x, y), (left, y), (right - 1, y), (x, top), (x, bottom - 1)):
                            self.assertEqual(drawing.hit_test(state, *point, scale=scale, width=width), action)
                            self.assertNotEqual(image.getpixel(point), bare.getpixel(point))
                        for point in ((left - 1, y), (right, y), (x, top - 1), (x, bottom)):
                            self.assertIsNone(drawing.hit_test(state, *point, scale=scale, width=width))
                        self.assertIsNone(drawing.hit_test(no_buttons, x, y, scale=scale, width=width))
                        self.assertIsNone(drawing.hit_test(SAMPLES["working"], x, y, scale=scale, width=width))

    def test_countdown_width_tracks_fraction(self):
        for scale in (1, 1.5, 2):
            for fraction in (0, .25, .62, 1):
                with self.subTest(scale=scale, fraction=fraction):
                    image = drawing.render(replace(SAMPLES["asking"], expires=fraction), scale=scale)
                    row = image.height - round(2.5 * scale)
                    bright = [x for x in range(image.width) if image.getpixel((x, row))[0] > 220]
                    if fraction == 0:
                        self.assertEqual(bright, [])
                    elif fraction == 1:
                        self.assertGreater(len(bright), image.width - 36 * scale)
                    else:
                        self.assertAlmostEqual(bright[-1] + 1, image.width * fraction, delta=2)

    def test_mute_buttons_match_their_painted_bounds_at_each_dpi(self):
        for scale in (1, 1.5, 2):
            for kind, state in SAMPLES.items():
                with self.subTest(scale=scale, kind=kind):
                    layout = drawing._layout(state, scale, 470, ())
                    if kind in ("hidden", *drawing.APPROVALS):
                        self.assertEqual(layout.mute_buttons, ())
                        continue
                    self.assertFalse(layout.buttons)
                    self.assertEqual(tuple(name for name, _ in layout.mute_buttons), ("mic", "speaker"))
                    unmuted = drawing.render(state, scale=scale)
                    bare = drawing.render(state, scale=scale, controls=False)
                    muted = drawing.render(replace(state, mic_muted=True, speaker_muted=True), scale=scale)
                    for action, (left, top, right, bottom) in layout.mute_buttons:
                        x, y = (left + right) // 2, (top + bottom) // 2
                        for px, py in ((x, y), (left, y), (right - 1, y), (x, top), (x, bottom - 1)):
                            self.assertEqual(drawing.hit_test(state, px, py, scale=scale), action)
                        self.assertIsNone(drawing.hit_test(state, right, y, scale=scale))
                        bounds = left, top, right, bottom
                        self.assertNotEqual(unmuted.crop(bounds).tobytes(), bare.crop(bounds).tobytes())
                        self.assertNotEqual(unmuted.crop(bounds).tobytes(), muted.crop(bounds).tobytes())

    def test_muted_resting_hint_fits(self):
        for scale in (1, 1.5, 2):
            state = replace(SAMPLES["resting"], mic_muted=True)
            self.assertEqual(drawing._layout(state, scale, 470, ()).lines, (drawing.MIC_OFF_TEXT,))

    def test_import_boundary_and_png_cli(self):
        tree = ast.parse((ROOT / "windows/v3voice_render.py").read_bytes())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [item.name for item in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.module == "v3voice_problems":
                    self.assertIn(node.level, (0, 1))
                else:
                    self.assertEqual(node.level, 0)
                names = [node.module]
            else:
                continue
            for name in names:
                self.assertIn(name.partition(".")[0], sys.stdlib_module_names | {"PIL", "numpy", "v3voice_problems"})

        with TemporaryDirectory() as folder, TemporaryDirectory() as home:
            subprocess.run([sys.executable, str(ROOT / "windows/v3voice_popup.py"), "--render-dir", folder],
                           env={**os.environ, "HOME": home}, capture_output=True, check=True, timeout=10)
            previews = {file.stem: file for file in Path(folder).glob("*.png")}
            self.assertEqual(previews.keys(), SAMPLES.keys() | {
                "listening-1", "listening-2", "listening-3", "resting-muted", "speaking-muted"})
            for name, path in previews.items():
                with Image.open(path) as image:
                    self.assertEqual(image.mode, "RGBA")
                    self.assertEqual(image.size, drawing.size(SAMPLES[name.split("-")[0]]))
            self.assertEqual(len({previews[f"listening-{i}"].read_bytes() for i in range(1, 4)}), 3)


class Events(unittest.TestCase):
    def test_state_event_and_unknown_states(self):
        hidden = drawing.PopupState()
        for state, expected in (("resting", "resting"), ("listening", "listening"), ("working", "working"),
                                ("speaking", "speaking"), ("asking", "asking"), ("unavailable", "problem")):
            with self.subTest(state=state):
                result = drawing.state_from_event(hidden, {"kind": "state", "state": state})
                self.assertEqual(result.kind, expected)
                self.assertFalse(result.buttons)
        listening = drawing.state_from_event(hidden, {"kind": "partial", "text": "open the"})
        self.assertIs(drawing.state_from_event(listening, {"kind": "state", "state": "listening"}), listening)
        self.assertIs(drawing.state_from_event(listening, {"kind": "state", "state": "other"}), listening)
        self.assertEqual(drawing.state_from_event(listening, {"kind": "state", "state": "hidden"}), hidden)

    def test_event_text_approval_and_audio_only_events(self):
        previous = drawing.PopupState(level=.6, t=4)
        rows = (
            ({"kind": "partial", "text": "open\x00\t the\x1b\u202e folder"}, "Listening", "open the folder"),
            ({"kind": "heard", "text": "Open the folder"}, "Working", "Open the folder"),
            ({"kind": "say", "text": "It is open"}, "Jarvis", "It is open"),
            ({"kind": "asking", "sentence": "Approve the action?", "expires_in": 60}, "Approve?", "Approve the action?"),
            ({"kind": "asking", "tool": "example", "expires_in": .5, "voice_allowed": False}, "Needs a click", "example"),
            ({"kind": "notice", "title": "Practice", "text": "Task complete"}, "Finished · Practice", "Task complete"),
        )
        for event, label, line in rows:
            with self.subTest(kind=event["kind"], label=label):
                result = drawing.state_from_event(previous, event)
                self.assertEqual((result.label, result.line), (label, line))
                self.assertEqual((result.level, result.t), (.6, 4))
                if event["kind"] == "asking":
                    self.assertTrue(result.buttons)
                    self.assertEqual(result.expires, 1)
                    self.assertIs(drawing.state_from_event(result, {"kind": "say", "text": line}), result)
        for kind in ("earcon", "flush", "unknown"):
            self.assertIs(drawing.state_from_event(previous, {"kind": kind, "name": "ack"}), previous)
        expired = drawing.state_from_event(previous, {"kind": "asking", "expires_in": 0})
        self.assertEqual((expired.expires, expired.buttons), (0, False))
        oversized = drawing.state_from_event(previous, {"kind": "say", "text": "a" * 10000})
        self.assertEqual(oversized.line, "a" * 600 + "…")

    def test_problem_reasons_use_the_table_without_drawing_codes(self):
        previous = drawing.PopupState()
        for event in ({"kind": "error"}, {"kind": "state", "state": "unavailable"}):
            for reason, expected in (*PROBLEMS.items(), ("brain_closed", UNKNOWN),
                                     *((f"made_up_{i}", UNKNOWN) for i in range(30))):
                with self.subTest(event=event, reason=reason):
                    state = drawing.state_from_event(previous, dict(event, reason=reason))
                    self.assertEqual(state.kind, "problem")
                    self.assertEqual((state.label, state.line, state.sub), expected)
                    layout = drawing._layout(state, 1, 470, ())
                    self.assertNotIn(reason, " ".join((*layout.label, *layout.lines, *layout.sub)).lower())
            sentence = "Audio device unavailable."
            state = drawing.state_from_event(previous, dict(event, reason=sentence), device_error=True)
            self.assertEqual((state.label, state.line, state.sub), (MICROPHONE[0], sentence, MICROPHONE[2]))
            state = drawing.state_from_event(previous, event, device_error=True)
            self.assertEqual((state.label, state.line, state.sub), MICROPHONE)
            state = drawing.state_from_event(previous, dict(event, reason=sentence))
            self.assertEqual((state.label, state.line, state.sub), UNKNOWN)

    def test_malformed_fields_and_approval_duration_bounds(self):
        previous = SAMPLES["working"]
        for event in ({"kind": []}, {"kind": "state", "state": {}}, {"kind": "say"},
                      {"kind": "partial", "text": []}, {"kind": "notice", "text": False},
                      {"kind": "asking", "expires_in": "30"}, {"kind": "asking", "id": {}}):
            with self.subTest(event=event):
                self.assertIs(drawing.state_from_event(previous, event), previous)
        asking = {"kind": "asking", "sentence": "Approve?", "id": "card", "digest": "digest"}
        for seconds in (-1, 0, float("nan"), float("inf"), 600.1, 600):
            with self.subTest(seconds=seconds):
                state = drawing.state_from_event(previous, dict(asking, expires_in=seconds))
                active = seconds == 600
                self.assertEqual((state.kind, state.buttons, state.expires), ("asking", active, float(active)))
                self.assertEqual((state.id, state.digest), ("card", "digest"))


class FakeWin32:
    def __init__(self):
        self.events = Queue()
        self.calls = Queue()
        self.work_scale = (-1600, -50, 0, 850), 1.5
        self.on_top = True
        self.watch = False
        self.draggable = False
        self.rect = self.move = None

    def open(self, handler, button_at, on_unmatched_mouse):
        self.owner = threading.get_ident()
        self._handler = handler
        self.button_at, self.on_unmatched_mouse = button_at, on_unmatched_mouse

    def handler(self, *event):
        self._handler(*event, monotonic_ns())

    def monitor(self):
        return self.work_scale

    def paint(self, position, dimensions, data):
        x, y = position
        width, height = dimensions
        self.rect = x, y, x + width, y + height
        self.painted_at = monotonic_ns()
        self.calls.put(("paint", (position, dimensions, len(data))))

    def set_draggable(self, enabled):
        self.draggable = enabled

    def hit_test(self, point=None):
        return popup.HTCAPTION if self.draggable and (point is None or not self.button_at(*point)) else popup.HTCLIENT

    def take_move(self):
        move, self.move = self.move, None
        return move

    def drag(self, rect, *, work_scale=None, during_move=None, point=None):
        def delivered():
            if self.hit_test(point) != popup.HTCAPTION or self.rect[:2] == rect[:2]:
                return
            if during_move is not None:
                during_move()
            self.rect = rect
            if work_scale is not None:
                self.work_scale = work_scale
            self.move = rect, *self.work_scale

        self.events.put(delivered)

    def hide(self):
        self.calls.put(("hide", None))

    def watch_mouse(self, enabled):
        self.watch = enabled

    def is_popup_at(self, x, y):
        return self.on_top

    def wake(self):
        self.events.put(None)

    def wait(self, timeout):
        self.calls.put(("wait", timeout))
        try:
            event = self.events.get(timeout=timeout)
        except Empty:
            return True
        if event:
            event()
        return True

    def close(self):
        self.watch = False
        self.calls.put(("close", threading.get_ident()))

    def until(self, kind, predicate=lambda value: True):
        for _ in range(100):
            name, value = self.calls.get(timeout=2)
            if name == kind and predicate(value):
                return value
        raise AssertionError(f"missing {kind} call")

    def mouse(self, *events):
        event_time = monotonic_ns()

        def delivered():
            for event in events:
                self._handler(*event, event_time)

        self.events.put(delivered)

    def sync(self):
        done = threading.Event()
        self.events.put(done.set)
        if not done.wait(2):
            raise AssertionError("message pump did not process the test event")


class Window(unittest.TestCase):
    def test_hook_point_lookup_uses_physical_coordinates(self):
        # Low-level hook callbacks run in the process DPI awareness (unaware), so
        # the lookup must switch to per-monitor v2 for physical hook points and
        # restore the previous context, even when the lookup fails.
        api = popup._Win32()
        api.hwnd = 9
        user = api.user = Mock()
        contexts = ["unaware"]

        def set_context(context):
            previous, contexts[-1:] = contexts[-1], [context]
            return previous

        user.SetThreadDpiAwarenessContext.side_effect = set_context
        user.WindowFromPoint.side_effect = lambda point: 9 if contexts[-1] == -4 else None
        self.assertTrue(api.is_popup_at(570, 1425))
        self.assertEqual(contexts, ["unaware"])
        point = user.WindowFromPoint.call_args.args[0]
        self.assertEqual((point.x, point.y), (570, 1425))
        user.WindowFromPoint.side_effect = OSError
        with self.assertRaises(OSError):
            api.is_popup_at(1, 2)
        self.assertEqual(contexts, ["unaware"])

    def test_native_cursor_and_missing_hook_messages(self):
        api = popup._Win32()
        user, gdi, kernel = Mock(), Mock(), Mock()
        user.LoadCursorW.side_effect = (12, 13)
        user.GetCursorPos.side_effect = lambda point: True
        user.SetThreadDpiAwarenessContext.return_value = 1
        user.CreateWindowExW.return_value = 2
        user.DefWindowProcW.return_value = 77
        user.GetMessageTime.return_value = 500
        user.CallNextHookEx.return_value = 0
        gdi.CreateCompatibleDC.return_value = 3
        kernel.CreateEventW.return_value = 4
        kernel.GetModuleHandleW.return_value = 5
        kernel.GetTickCount64.return_value = 500
        user.RegisterClassW.side_effect = lambda klass: self.assertEqual(klass._obj.cursor, 12) or 6
        hit, mouse, unmatched = Mock(return_value=True), Mock(), Mock()
        with patch.object(ctypes, "WinDLL", create=True, side_effect=(user, gdi, kernel)), patch.object(
                ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE, create=True):
            api.open(mouse, hit, unmatched)
        self.addCleanup(api.close)
        self.assertEqual([call.args for call in user.LoadCursorW.call_args_list],
                         [(None, popup.IDC_ARROW), (None, popup.IDC_HAND)])
        self.assertEqual(api.window_proc(api.hwnd, popup.WM_SETCURSOR, 0, popup.HTCLIENT), 1)
        user.SetCursor.assert_called_once_with(13)
        hit.return_value = False
        self.assertEqual(api.window_proc(api.hwnd, popup.WM_SETCURSOR, 0, popup.HTCAPTION), 1)
        user.SetCursor.assert_called_with(12)
        self.assertEqual(api.window_proc(api.hwnd, popup.WM_SETCURSOR, 0, 10), 77)
        api.set_draggable(True)
        position = (0xFFFF & -113) | ((0xFFFF & -24) << 16)
        self.assertEqual(api.window_proc(api.hwnd, popup.WM_NCHITTEST, 0, position), popup.HTCAPTION)
        hit.assert_called_with(-113, -24)
        hit.return_value = True
        self.assertEqual(api.window_proc(api.hwnd, popup.WM_NCHITTEST, 0, position), popup.HTCLIENT)
        api.set_draggable(False)

        user.SetWindowsHookExW.return_value = 7
        api.watch_mouse(True)
        event = popup._MouseEvent(time=500)
        api.mouse_proc(0, popup.WM_LBUTTONDOWN, ctypes.addressof(event))
        api.window_proc(api.hwnd, popup.WM_LBUTTONDOWN, 0, 0)
        unmatched.assert_not_called()
        api.window_proc(api.hwnd, popup.WM_LBUTTONUP, 0, 0)
        unmatched.assert_called_once_with()
        mouse.assert_called_once_with(0, popup.WM_LBUTTONDOWN, 0, 0, 500)

        # An unmatched button message means the hook may be gone: the next pump pass
        # reinstalls it, a bounded number of times, and window messages never click.
        user.PeekMessageW.return_value = False
        user.MsgWaitForMultipleObjectsEx.return_value = 0
        user.SetWindowsHookExW.reset_mock()
        user.UnhookWindowsHookEx.return_value = True
        user.SetWindowsHookExW.return_value = 8
        self.assertTrue(api.wait(0))
        user.UnhookWindowsHookEx.assert_called_with(7)
        self.assertEqual(api.hook, 8)
        self.assertTrue(api.take_rehooked())
        self.assertFalse(api.take_rehooked())
        mouse.assert_called_once()
        for _ in range(popup._REHOOK_LIMIT + 2):
            api.window_proc(api.hwnd, popup.WM_LBUTTONUP, 0, 0)
            api.wait(0)
        self.assertEqual(user.SetWindowsHookExW.call_count, popup._REHOOK_LIMIT)
        mouse.assert_called_once()
        self.assertTrue(api.wait(0))
        self.assertEqual(user.SetWindowsHookExW.call_count, popup._REHOOK_LIMIT)
        user.SetWindowsHookExW.return_value = 7
        api.hook = 7

        user.UnhookWindowsHookEx.return_value = False
        with patch.object(ctypes, "get_last_error", return_value=1404, create=True), patch.object(
                ctypes, "WinError", return_value=OSError("fixture invalid hook handle"), create=True):
            try:
                api.watch_mouse(False)
            except OSError:
                self.fail("a hook Windows already removed must not stop the pop-up")
        self.assertIsNone(api.hook)

    def test_hover_and_drop_reasons_use_shown_buttons_and_are_bounded(self):
        fake, received, drops = FakeWin32(), [], []
        state = replace(SAMPLES["asking"], id="fixture-id", digest="fixture-digest")
        with patch.object(popup, "monotonic", return_value=100.0) as now:
            with closing(popup.Popup(received.append, on_drop=drops.append, win32=fake)) as window:
                window.set(state, click_expires_in=20)
                position, _, _ = fake.until("paint")
                fake.sync()
                left, top, _, _ = dict(drawing._layout(state, 1.5, 470, ()).buttons)["approve"]
                x, y = position[0] + left + 5, position[1] + top + 5
                down, up = (0, popup.WM_LBUTTONDOWN, x, y), (0, popup.WM_LBUTTONUP, x, y)
                self.assertTrue(fake.button_at(x, y))
                self.assertFalse(fake.button_at(position[0] + 10, y))
                fake.events.put(lambda: fake._handler(*down, fake.painted_at))
                fake.mouse((popup.LLMHF_INJECTED, *up[1:]), up)
                fake.events.put(fake.on_unmatched_mouse)
                fake.sync()
                self.assertEqual(drops, ["stale paint", "injected", "press/release mismatch"])
                self.assertEqual(received, [])

                window.set(state, click_expires_in=20)
                fake.until("paint")
                fake.events.put(fake.on_unmatched_mouse)
                fake.mouse((0, popup.WM_LBUTTONDOWN, position[0] + 10, y))
                fake.sync()
                self.assertEqual(drops[3:], ["hook event missing or late", "missed buttons"])
                now.return_value = 120.0
                self.assertFalse(fake.button_at(x, y))
                fake.mouse(down, up)
                fake.sync()
                self.assertEqual(drops[-1], "not clickable")
                self.assertEqual(received, [])

    def test_click_flags_and_bgra_conversion(self):
        for flags in (popup.LLMHF_INJECTED, popup.LLMHF_LOWER_IL_INJECTED, 3):
            self.assertFalse(popup.physical_click(flags, popup.WM_LBUTTONUP))
        self.assertTrue(popup.physical_click(0, popup.WM_LBUTTONUP))
        self.assertFalse(popup.physical_click(0, popup.WM_LBUTTONDOWN))
        self.assertFalse(popup.physical_click(0, 0x0205))  # WM_RBUTTONUP
        image = Image.new("RGBA", (2, 1))
        image.putdata([(200, 100, 50, 128), (255, 100, 20, 0)])
        self.assertEqual(popup.premultiplied_bgra(image), bytes((25, 50, 100, 128, 0, 0, 0, 0)))

    def test_thread_placement_redraw_hide_and_close(self):
        fake = FakeWin32()
        window = popup.Popup(win32=fake)
        self.addCleanup(window.close)
        self.assertIsNone(fake.until("wait"))
        state = SAMPLES["working"]
        worker = threading.Thread(target=window.set, args=(state,))
        worker.start()
        worker.join(2)
        self.assertFalse(worker.is_alive())
        dimensions = drawing.size(state, scale=1.5)
        expected = (-1153, 730 - dimensions[1])
        self.assertEqual(fake.until("paint"), (expected, dimensions, dimensions[0] * dimensions[1] * 4))
        self.assertLessEqual(fake.until("wait"), 1 / 30)
        self.assertEqual(fake.until("paint")[0], expected)  # redraw without set()

        fake.work_scale = (1920, 40, 4480, 1440), 2
        state = SAMPLES["resting"]
        window.set(state)
        dimensions = (656, 76)
        position, _, _ = fake.until("paint", lambda entry: entry[1] == dimensions)
        self.assertEqual(position, (2872, 1204))
        fake.sync()
        with patch.object(drawing, "render", wraps=drawing.render) as render:
            window.set(replace(state))
            fake.sync()
            render.assert_not_called()
        window.set(SAMPLES["hidden"])
        fake.until("hide")
        self.assertIsNone(fake.until("wait"))
        window.close()
        self.assertEqual(fake.until("close"), fake.owner)
        self.assertIsNone(window.error)
        self.assertFalse(window._thread.is_alive())

    def test_only_a_physical_pair_on_the_current_button_delivers(self):
        fake = FakeWin32()
        received = []
        window = popup.Popup(received.append, win32=fake)
        self.addCleanup(window.close)
        state = SAMPLES["asking"]
        window.set(state)
        position, _, _ = fake.until("paint")
        fake.sync()
        self.assertTrue(fake.watch)
        buttons = dict(drawing._layout(state, 1.5, 470, ()).buttons)
        left, top, right, bottom = buttons["approve"]
        x, y = position[0] + (left + right) // 2, position[1] + (top + bottom) // 2
        down, up = (0, popup.WM_LBUTTONDOWN, x, y), (0, popup.WM_LBUTTONUP, x, y)
        fake.mouse(up, down, (popup.LLMHF_INJECTED, *up[1:]), up)
        fake.mouse((popup.LLMHF_LOWER_IL_INJECTED, *down[1:]), up)
        fake.mouse(down, (0, popup.WM_LBUTTONUP, position[0] + 5, y))
        fake.sync()
        self.assertEqual(received, [])
        fake.on_top = False
        fake.mouse(down, up)
        fake.sync()
        self.assertEqual(received, [])
        fake.on_top = True
        fake.mouse(down)
        fake.sync()
        new = replace(state, line="A new approval?", id="replacement", digest="replacement-digest")
        window.set(new)
        fake.until("paint")
        fake.mouse(up)
        fake.sync()
        self.assertEqual(received, [])
        fake.mouse(down, up, down, up)
        fake.sync()
        self.assertEqual(received, [{"id": new.id, "digest": new.digest, "decision": "approve"}])
        window.set(SAMPLES["hidden"])
        fake.until("hide")
        self.assertFalse(fake.watch)

    def test_mute_requires_a_current_physical_pair_and_has_its_own_callback(self):
        fake = FakeWin32()
        approvals, mutes = [], []
        with closing(popup.Popup(approvals.append, on_mute=mutes.append, win32=fake)) as window:
            state = SAMPLES["resting"]
            window.set(state)
            position, _, _ = fake.until("paint")
            fake.sync()
            self.assertTrue(fake.watch)
            buttons = dict(drawing._layout(state, 1.5, 470, ()).mute_buttons)

            def events(action):
                left, top, right, bottom = buttons[action]
                x, y = position[0] + (left + right) // 2, position[1] + (top + bottom) // 2
                return (0, popup.WM_LBUTTONDOWN, x, y), (0, popup.WM_LBUTTONUP, x, y)

            down, up = events("mic")
            sound_down, sound_up = events("speaker")
            fake.mouse((popup.LLMHF_INJECTED, *down[1:]), up)
            fake.mouse(down, (popup.LLMHF_LOWER_IL_INJECTED, *up[1:]))
            fake.mouse(down, sound_up)
            fake.sync()
            self.assertEqual(mutes, [])
            fake.mouse(down)
            fake.sync()
            window.set(replace(state, speaker_muted=True))
            fake.until("paint")
            fake.mouse(up)
            fake.sync()
            self.assertEqual(mutes, [])
            fake.mouse(down, up)
            fake.mouse(sound_down, sound_up)
            fake.sync()
            self.assertEqual(mutes, ["mic", "speaker"])
            self.assertEqual(approvals, [])

    def test_approval_countdown_keeps_the_target_until_expiry(self):
        fake = FakeWin32()
        received = []
        state = SAMPLES["needs_click"]
        decision = {"id": state.id, "digest": state.digest, "decision": "deny"}
        with patch.object(popup, "monotonic", return_value=100.0) as now:
            with closing(popup.Popup(received.append, win32=fake)) as window:
                window.set(state, expires_in=3)
                position, _, _ = fake.until("paint")
                self.assertAlmostEqual(fake.until("wait"), 0.1)
                left, top, right, bottom = dict(drawing._layout(state, 1.5, 470, ()).buttons)["deny"]
                x, y = position[0] + (left + right) // 2, position[1] + (top + bottom) // 2
                down, up = (0, popup.WM_LBUTTONDOWN, x, y), (0, popup.WM_LBUTTONUP, x, y)
                fake.mouse(down)
                fake.sync()
                now.return_value = 101.0
                fake.wake()
                fake.until("paint")
                fake.mouse(up)
                fake.sync()
                self.assertEqual(received, [decision])

                window.set(state, expires_in=3)
                fake.until("paint")
                fake.mouse(down)
                fake.sync()
                now.return_value = 104.0
                fake.mouse(up)
                fake.sync()
                self.assertEqual(received, [decision])
                self.assertTrue(fake.watch)
                self.assertFalse(fake.button_at(x, y))

    def test_refresh_keeps_deadline_and_requires_the_same_shown_target(self):
        state = SAMPLES["asking"]
        changes = {
            "different card": replace(state, id="other-id"),
            "different digest": replace(state, digest="other-digest"),
            "different question": replace(state, line="A replaced question."),
            "same question moved": state,
        }
        for case, changed in changes.items():
            with self.subTest(case=case):
                fake, received = FakeWin32(), []
                with closing(popup.Popup(received.append, win32=fake)) as window:
                    window.set(state, click_expires_in=10)
                    position, _, _ = fake.until("paint")
                    left, top, _, _ = dict(drawing._layout(state, 1.5, 470, ()).buttons)["approve"]
                    x, y = position[0] + left + 5, position[1] + top + 5
                    fake.mouse((0, popup.WM_LBUTTONDOWN, x, y))
                    fake.sync()
                    if case == "same question moved":
                        fake.work_scale = (-1610, -50, -10, 850), 1.5
                    window.set(changed, expires_in=5, click_expires_in=12, refresh=True)
                    fake.until("paint")
                    if case == "same question moved":
                        # Returning to the original geometry cannot revive the old press.
                        fake.work_scale = (-1600, -50, 0, 850), 1.5
                        window.set(state, expires_in=5, click_expires_in=12, refresh=True)
                        fake.until("paint")
                    fake.mouse((0, popup.WM_LBUTTONUP, x, y))
                    fake.sync()
                    self.assertEqual(received, [])
        fake, received = FakeWin32(), []
        with patch.object(popup, "monotonic", return_value=100.0) as now:
            with closing(popup.Popup(received.append, win32=fake)) as window:
                window.set(state, click_expires_in=10)
                fake.until("paint")
                now.return_value = 105
                window.set(state, expires_in=7, click_expires_in=12, refresh=True)
                fake.until("paint")
                now.return_value = 110
                fake.wake()
                fake.until("paint")
                fake.sync()
                self.assertTrue(fake.watch)

    def test_notice_leaves_the_approval_target_and_deadline_in_place(self):
        fake = FakeWin32()
        received = []
        state = SAMPLES["asking"]
        with patch.object(popup, "monotonic", return_value=100.0) as now:
            with closing(popup.Popup(received.append, win32=fake)) as window:
                window.set(state, expires_in=10)
                position, size, _ = fake.until("paint")
                left, top, right, bottom = dict(drawing._layout(state, 1.5, 470, ()).buttons)["deny"]
                x, y = position[0] + (left + right) // 2, position[1] + (top + bottom) // 2
                fake.mouse((0, popup.WM_LBUTTONDOWN, x, y))
                fake.sync()
                window.notice(SAMPLES["finished"])
                paint_at, stacked, _ = fake.until("paint", lambda row: row[1][1] > size[1])
                self.assertEqual(paint_at[1] + stacked[1], position[1] + size[1])
                fake.mouse((0, popup.WM_LBUTTONUP, x, y))
                fake.sync()
                self.assertEqual(received, [{"id": state.id, "digest": state.digest, "decision": "deny"}])
                now.return_value += 6
                fake.wake()
                self.assertEqual(fake.until("paint", lambda row: row[1] == size)[0], position)
                self.assertEqual(window._countdown, (110.0, 10))

    @unittest.skipIf(os.name == "nt", "The default adapter opens a native window on Windows")
    def test_off_windows_default_is_inert(self):
        window = popup.Popup()
        window.set(SAMPLES["listening"])
        window.close()
        self.assertIsNone(window._thread)

    def test_set_tolerates_malformed_state_fields(self):
        fake = FakeWin32()
        window = popup.Popup(win32=fake)
        self.addCleanup(window.close)
        window.set(drawing.PopupState(kind=[], t=10**400))
        window.set(replace(SAMPLES["asking"], label=[], line={}, sub=object(),
                           expires=None, buttons=True, t=10**400), expires_in=30)
        fake.until("paint")
        self.assertIsNone(fake.until("wait"))
        self.assertTrue(fake.watch)
        self.assertIsNone(window.error)


if __name__ == "__main__":
    unittest.main()
