"""A dry run of the owner-run `jarvis computer` check against a made-up desktop.

`tests/v3/computer_live_smoke.py` acts on a real desktop and is never run here.
This drives its `check` function with the real ComputerDrive over a fake bridge.
"""
from base64 import b64encode
from io import BytesIO
from pathlib import Path
from random import Random
import sys
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parent))

import computer_live_smoke as smoke  # noqa: E402
from jarvis.desktop import DesktopError  # noqa: E402
from jarvis.v3.computer import ComputerDrive  # noqa: E402

SIZE = (800, 600)
MENU_BUTTON = (10, 30, 60, 54)
VIEW_BUTTON = (65, 30, 115, 54)
MENU = (10, 54, 210, 300)
STATUS_ITEM = (10, 110, 210, 135)
STATUS_STRIP = (0, SIZE[1] - 22, SIZE[0] - 1, SIZE[1] - 1)
NOTEPAD, OTHER, CHARMAP = "n" * 16, "o" * 16, "c" * 16


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def sleep(self, seconds):
        self.now += seconds

    def monotonic(self):
        return self.now


def inside(box, x, y):
    return box[0] <= x < box[2] and box[1] <= y < box[3]


class FakeWindows:
    """A Notepad showing the check file, one other window, and later Character Map."""

    def __init__(self, *, reversed_wheel=False, menus_reachable=True, charmap_takes_front=True,
                 notepad_title="scroll-check.txt - Notepad", stolen_after=None, other_accepts_input=False,
                 charmap_appears=True, front_works=True, status_item=True, view_button=True,
                 status_item_once=False, far_change_with_menu=False):
        self.connected, self.calls = True, []
        self.front, self.top, self.menu_open, self.charmap = None, 2000, False, False
        self.reversed_wheel, self.menus_reachable = reversed_wheel, menus_reachable
        self.status_item, self.view_button = status_item, view_button
        self.status_item_once = status_item_once  # the item is gone after its first click
        self.far_change_with_menu = far_change_with_menu  # something far from the menu changes with it
        self.status_visible, self.status_toggles = True, 0
        self.charmap_takes_front, self.notepad_title = charmap_takes_front, notepad_title
        self.stolen_after = stolen_after  # the other window takes the front after this many listings
        self.other_accepts_input = other_accepts_input
        self.charmap_appears, self.front_works = charmap_appears, front_works
        rng = Random(7)
        self.page = Image.new("L", (SIZE[0], 6000), "white")
        draw = ImageDraw.Draw(self.page)
        for y in range(0, 6000, 14):
            draw.text((60, y), f"line {y} " + "note " * rng.randrange(1, 12), fill="black")

    def open_program(self, name):
        if name == "notepad":
            self.front = NOTEPAD
        elif self.charmap_appears:
            self.charmap = True
            if self.charmap_takes_front:
                self.front = CHARMAP

    def rows(self):
        rows = [{"window": OTHER, "app": "chrome.exe", "title": "Private page", "access": "drivable"}]
        if self.front is not None:
            rows.append({"window": NOTEPAD, "app": "Notepad.exe", "title": self.notepad_title, "access": "drivable"})
        if self.charmap:
            rows.append({"window": CHARMAP, "app": "charmap.exe", "title": "Glyph picker", "access": "drivable"})
        return [{**row, "front": row["window"] == self.front} for row in rows]

    def picture(self):
        image = Image.new("L", SIZE, "white")
        image.paste(self.page.crop((0, self.top, SIZE[0], self.top + SIZE[1] - 60)), (0, 60))
        draw = ImageDraw.Draw(image)
        draw.rectangle(MENU_BUTTON, outline="black")
        if self.view_button:
            draw.rectangle(VIEW_BUTTON, outline="black")
        if self.status_visible:
            draw.rectangle(STATUS_STRIP, fill=230)
        if self.menu_open:
            draw.rectangle(MENU, fill=200, outline="black")
            if self.far_change_with_menu:
                draw.rectangle((700, 400, 703, 420), fill="black")
        buffer = BytesIO()
        image.save(buffer, format="PNG")
        return {"image_b64": b64encode(buffer.getvalue()).decode(), "size": list(SIZE), "bytes": 1, "marks": 0}

    def request(self, op, timeout=90.0, *, require_pair=False, current=None, **fields):
        self.calls.append((op, fields))
        if op == "windows":
            listings = sum(1 for name, _ in self.calls if name == "windows")
            if self.stolen_after is not None and listings > self.stolen_after:
                self.front = OTHER
            return {"windows": self.rows()}
        if op == "window_screenshot" and fields["window"] in (OTHER, CHARMAP):
            return self.picture()  # looking at the front window is allowed; acting on it is not
        if op == "window_front" and fields["window"] in (NOTEPAD, CHARMAP):
            if not self.front_works:
                raise DesktopError("Refused: Windows did not bring that window to the front.")
            self.front = fields["window"]
            return {"front": True}
        if fields["window"] == OTHER and self.other_accepts_input and op != "window_front":
            return {"name": "Example", "role": "document", "rect": [0, 0, 1, 1]}  # recorded in self.calls
        if fields["window"] != NOTEPAD:
            raise AssertionError(f"{op} reached a window other than the check's Notepad")
        if op == "window_screenshot":
            return self.picture()
        x, y = fields["x"], fields["y"]
        on_menu = self.menu_open and inside(MENU, x, y)
        if on_menu and (not self.menus_reachable or fields.get("popups") is not True):
            raise DesktopError("Refused: The requested point is covered.")
        on_view = self.view_button and inside(VIEW_BUTTON, x, y)
        on_status = on_menu and self.menu_open == "view" and self.status_item and inside(STATUS_ITEM, x, y)
        if op == "window_probe":
            if on_status:
                return {"name": "Status bar", "role": "menuitem", "rect": [0, 0, 1, 1]}
            if on_view:
                return {"name": "View", "role": "menuitem", "rect": [0, 0, 1, 1]}
            if on_menu or inside(MENU_BUTTON, x, y):
                return {"name": "File", "role": "menuitem", "rect": [0, 0, 1, 1]}
            return {"name": "Text editor", "role": "document", "rect": [0, 0, 1, 1]}
        if self.front != NOTEPAD:
            raise DesktopError("Refused: Another window covers this point.")
        if op == "window_click":
            if on_status:
                self.status_visible = not self.status_visible
                self.status_toggles += 1
                self.status_item = self.status_item and not self.status_item_once
            self.menu_open = "view" if on_view else "file" if inside(MENU_BUTTON, x, y) else False
            return {"clicked": True}
        if op == "window_scroll":
            self.top -= fields["amount"] * 40 * (-1 if self.reversed_wheel else 1)
            return {"scrolled": fields["amount"]}
        raise AssertionError(f"unexpected bridge op {op}")


class ComputerLiveReviewCheck(unittest.TestCase):
    def run_check(self, **options):
        desktop, output, records = FakeWindows(**options), [], []
        report = smoke.base.Report(output.append)
        drive = ComputerDrive(desktop, enabled=lambda: True, log=records.append)

        def ask(op, **fields):
            return desktop.request(op, scope="direct", hud_sensitive=None, **fields)

        with patch.object(smoke, "time", FakeClock()):
            self.skipped = smoke.check(drive, drive.start(), ask, report, desktop.open_program, records)
        return desktop, report, output

    def test_a_working_desktop_passes_every_step(self):
        desktop, report, output = self.run_check()
        self.assertEqual(report.failed, [], output)
        ops = [op for op, _ in desktop.calls]
        for op in ("window_click", "window_scroll", "window_front"):
            self.assertIn(op, ops)
        text = "\n".join(output)
        self.assertIn("PASS  the click opened the menu", text)
        self.assertIn("PASS  a click inside the open menu reached its item", text)
        self.assertIn("PASS  the status bar is back as it was", text)
        self.assertEqual(desktop.status_toggles, 2)
        self.assertTrue(desktop.status_visible)
        self.assertIn("Character Map took the front by itself", text)
        self.assertIn("PASS  Notepad is in front again", text)
        self.assertIn("PASS  after stop the code no longer works", text)
        self.assertEqual(self.skipped, [])
        # Waiting for a window prints one line, not one per look.
        self.assertLessEqual(sum(line == "PASS  windows" for line in output), 2)

    def test_a_bridge_that_refuses_the_menu_fails_the_pick_without_restoring(self):
        desktop, report, output = self.run_check(menus_reachable=False)
        self.assertEqual(report.failed, ["a click inside the open menu reached its item"], output)
        self.assertNotIn("click (View again)", "\n".join(output))
        self.assertNotIn("the status bar is back as it was", "\n".join(output))
        self.assertEqual(desktop.status_toggles, 0)
        self.assertEqual(self.skipped, [])

    def test_a_missing_status_item_is_skipped_and_the_menu_is_closed(self):
        desktop, report, output = self.run_check(status_item=False)
        self.assertEqual(report.failed, [], output)
        self.assertEqual(self.skipped, ["picking from a menu"])
        self.assertIn("SKIP  the Status bar item was not found", "\n".join(output))
        self.assertFalse(desktop.menu_open)
        self.assertEqual(desktop.status_toggles, 0)

    def test_file_is_opened_when_view_is_missing_and_picking_is_skipped(self):
        desktop, report, output = self.run_check(view_button=False)
        self.assertEqual(report.failed, [], output)
        self.assertEqual(self.skipped, ["picking from a menu"])
        self.assertIn("PASS  the click opened the menu", "\n".join(output))
        self.assertIn("SKIP  the View menu button was not found", "\n".join(output))
        self.assertFalse(desktop.menu_open)

    def test_a_reversed_wheel_fails_the_wheel_step(self):
        _, report, _ = self.run_check(reversed_wheel=True)
        self.assertEqual(report.failed, ["the wheel moved the page the way the command says"])

    def test_another_front_window_is_never_clicked(self):
        # Notepad shows some other file: the front window is not the check's, so nothing may be sent to it.
        desktop, report, _ = self.run_check(notepad_title="Private notes - Notepad")
        self.assertEqual(report.failed, ["Notepad showing the check file is listed"])
        self.assertEqual({op for op, _ in desktop.calls}, {"windows"})

    def test_a_window_that_takes_the_front_before_the_first_picture_stops_the_run(self):
        desktop, report, output = self.run_check(stolen_after=1)
        self.assertEqual(report.failed, ["the front window is still the check's Notepad (start)"], output)
        self.assertEqual({op for op, _ in desktop.calls}, {"windows", "window_screenshot"})

    def test_a_window_that_takes_the_front_later_gets_no_click_or_wheel(self):
        # From the review: only the first screenshot was checked, so a later one of another
        # window would have been clicked and scrolled.
        for behind in (False, True):  # Character Map opens in front, or behind and is brought forward
            for listings in range(1, 18):
                with self.subTest(behind=behind, listings=listings):
                    desktop, report, output = self.run_check(stolen_after=listings, other_accepts_input=True,
                                                             charmap_takes_front=not behind)
                    self.assertFalse([(op, fields) for op, fields in desktop.calls
                                      if op in ("window_probe", "window_click", "window_scroll", "window_front")
                                      and fields.get("window") == OTHER], output)
                    if listings <= 12:  # later ones land after the last action, and the run passes
                        self.assertTrue(report.failed, output)

    def test_another_notepad_with_a_similar_file_name_is_never_acted_on(self):
        # The last three are from the review: a name that only starts like the check file's.
        for title in ("my-scroll-check-notes.txt - Notepad", "Notes about scroll-check - Notepad",
                      "scroll-check-personal.txt - Notepad", "scroll-check.txt.bak - Notepad",
                      "scroll-checks - Notepad"):
            with self.subTest(title=title):
                desktop, report, _ = self.run_check(notepad_title=title)
                self.assertEqual({op for op, _ in desktop.calls}, {"windows"})
                self.assertTrue(report.failed)

    def test_the_check_file_shown_without_its_extension_still_counts(self):
        _, report, output = self.run_check(notepad_title="scroll-check - Notepad")
        self.assertEqual(report.failed, [], output)

    def test_a_status_bar_that_could_not_be_put_back_is_said_plainly(self):
        # From the review: the first pick went through and the way back did not.
        desktop, report, output = self.run_check(status_item_once=True)
        self.assertEqual(desktop.status_toggles, 1)
        self.assertIn("the status bar is back as it was", report.failed)
        self.assertIn("NOTE  the status bar of that Notepad may be left switched; View > Status bar puts it back",
                      output)

    def test_a_change_far_from_the_menu_does_not_hide_its_items(self):
        # From the owner's run: the changed area was far wider than the menu, its middle missed
        # the menu, and the status bar was not put back.
        desktop, report, output = self.run_check(far_change_with_menu=True)
        self.assertEqual(report.failed, [], output)
        self.assertEqual(desktop.status_toggles, 2)
        self.assertIs(desktop.status_visible, True)

    def test_a_restored_status_bar_prints_no_note(self):
        desktop, _, output = self.run_check()
        self.assertEqual(desktop.status_toggles, 2)
        self.assertFalse([line for line in output if line.startswith("NOTE")], output)

    def test_unsaved_changes_in_the_title_still_count_as_the_check_file(self):
        _, report, output = self.run_check(notepad_title="*scroll-check.txt - Notepad")
        self.assertEqual(report.failed, [], output)

    def test_output_never_carries_a_window_title(self):
        _, _, output = self.run_check()
        text = "\n".join(output)
        for title in ("Private page", "scroll-check.txt - Notepad", "Glyph picker"):
            self.assertNotIn(title, text)

    def fronts(self, desktop):
        return [fields["window"] for op, fields in desktop.calls if op == "window_front"]

    def test_charmap_staying_behind_is_brought_forward_and_notepad_back(self):
        # From the owner's first run: Character Map opened behind Notepad, and the switch was skipped.
        desktop, report, output = self.run_check(charmap_takes_front=False)
        self.assertEqual(report.failed, [], output)
        self.assertEqual(self.skipped, [])
        self.assertEqual(self.fronts(desktop), [CHARMAP, NOTEPAD])
        text = "\n".join(output)
        self.assertIn("PASS  Character Map came to the front", text)
        self.assertIn("PASS  a click needs a new screenshot after switching windows", text)
        self.assertIn("PASS  Notepad is in front again", text)

    def test_a_refused_switch_fails_the_run_and_the_way_back_is_marked_untested(self):
        desktop, report, output = self.run_check(charmap_takes_front=False, front_works=False)
        self.assertEqual(report.failed, ["front (bring Character Map forward)"], output)
        self.assertEqual(self.skipped, ["bringing Notepad back"])
        self.assertEqual(self.fronts(desktop), [CHARMAP])

    def test_charmap_never_listed_marks_switching_untested_without_failing(self):
        desktop, report, output = self.run_check(charmap_appears=False)
        self.assertEqual(report.failed, [], output)
        self.assertEqual(self.skipped, ["switching windows"])
        self.assertEqual(self.fronts(desktop), [])
        self.assertIn("SKIP  Character Map did not appear in the window list; switching windows is not tested",
                      "\n".join(output))

if __name__ == "__main__":
    unittest.main()
