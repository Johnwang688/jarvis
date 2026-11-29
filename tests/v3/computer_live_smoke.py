"""Owner-run check of `jarvis computer` on a real Windows desktop, without the daemon.

This one ACTS, through the same code the daemon runs (jarvis/v3/computer.py):
it opens Notepad on a throwaway text file, takes pictures of the front window,
clicks in Notepad, turns the wheel there, and uses its View menu to toggle
the status bar and restore it. It then opens Character Map, brings it to the
front if it did not come by itself, and brings Notepad back to the front. It
clicks only the check's Notepad or its pop-up, presses no key and types nothing.
Run it yourself from WSL, at the desk, hands off the mouse and keyboard (about
a minute):

    PYTHONPATH=$PWD .venv/bin/python tests/v3/computer_live_smoke.py

It starts its own Windows bridge on a private port and builds its own driving
permission in this process: the installed daemon is not contacted, restarted or
changed. It prints program names, roles, counts and sizes, never window titles
or pixels. Notepad and Character Map are left open; close them yourself.
"""
from collections import Counter
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(Path(__file__).resolve().parent)]

import window_act_smoke as base  # noqa: E402
from jarvis import desktop  # noqa: E402
from jarvis.v3.computer import ComputerDrive, ComputerError  # noqa: E402

CHARMAP = "/mnt/c/Windows/System32/charmap.exe"
RAW_SCOPE = "computer-live-smoke"


def is_check_window(reply):
    """Whether a screenshot or window row is the Notepad showing the check file."""
    # The title starts with the file's name ("*" marks unsaved changes); a file that merely
    # has the name somewhere in its own is another window.
    title = (reply.get("title") or "").casefold().lstrip("*")
    for name in (base.CHECK_FILE + ".txt", base.CHECK_FILE):
        if title == name or title.startswith(name + " "):
            return (reply.get("app") or "").casefold() == "notepad.exe"
    return False


def changed_box(before, after):
    """The rectangle (left, top, right, bottom) holding every pixel that differs, or None."""
    import numpy

    first, second = (base._pixels(shot, text_area=False) for shot in (before, after))
    if first.shape != second.shape:
        return None
    rows, columns = numpy.nonzero(first != second)
    if not len(rows):
        return None
    return int(columns.min()), int(rows.min()), int(columns.max()) + 1, int(rows.max()) + 1


def find_menu(probe, size):
    """Return the name and point of a menu button, preferring View."""
    fallback = None
    for y in range(20, min(size[1], 130), 12):
        for x in range(10, min(size[0], 420), 14):
            try:
                under = probe(x, y)
            except desktop.DesktopError:
                continue
            name = (under.get("name") or "").casefold()
            if under.get("role") == "menuitem" and name in base.MENUS:
                if name == "view":
                    return name, (x, y)
                if fallback is None:
                    fallback = name, (x, y)
    return fallback


def status_bar_difference(before, after):
    """Return the fraction of pixels changed in the bottom strip, or None if resized."""
    first, second = (base._pixels(shot, text_area=False) for shot in (before, after))
    if first.shape != second.shape:
        return None
    return float((first[-32:] != second[-32:]).mean())


def is_charmap(reply):
    return (reply.get("app") or "").casefold() == "charmap.exe"


class WrongWindow(Exception):
    """The front window is not the check's Notepad, so the run must not act any further."""


def check(drive, code, ask, report, open_program, records):
    """The whole run. `ask(op, **fields)` reaches the bridge directly, for read-only looks.

    Returns what could not be tested, as a list of short phrases.
    """
    skipped = []
    try:
        _check(drive, code, ask, report, open_program, records, skipped)
    except WrongWindow:
        report.out("      Stopping here: nothing is clicked in any other window.")
    finally:
        drive.stop("check finished")
    return skipped


def _check(drive, code, ask, report, open_program, records, skipped):
    out = report.out

    def skip(what, why):
        skipped.append(what)
        out(f"SKIP  {why}; {what} is not tested")

    def look(name, *, direct_window=None, notepad=True):
        """Check driving screenshots before input. Direct shots only refresh the probe scope."""
        time.sleep(base.SETTLE)
        if direct_window is not None:
            return report.step(f"screenshot ({name})", lambda: ask("window_screenshot", window=direct_window))
        shot = report.step(f"screenshot ({name})", lambda: drive.screenshot(code))
        if notepad and shot is not None and not is_check_window(shot):
            report.verdict(f"the front window is still the check's Notepad ({name})", False,
                           f"program {shot['app'] or '?'}")
            raise WrongWindow
        return shot

    def numbered(*, quiet=False):
        """The numbered window list and the check's Notepad in it. `quiet` is for waiting loops:
        only a failure is printed."""
        if quiet:
            try:
                rows = drive.windows(code)
            except Exception as exc:  # the point is to see every failure
                report.verdict("windows", False, f"{type(exc).__name__}: {exc}")
                return None, None
        else:
            rows = report.step("windows", lambda: drive.windows(code))
            if rows is None:
                return None, None
        return rows, next((row for row in rows if is_check_window(row)), None)

    # 1. Notepad comes up and is the front window.
    open_program("notepad")
    row, deadline = None, time.monotonic() + 15
    while row is None and time.monotonic() < deadline:
        time.sleep(0.5)
        rows, row = numbered(quiet=True)
        if rows is None:
            return
    if row is None:
        report.verdict("Notepad showing the check file is listed", False, "it did not appear within 15 seconds")
        return
    out("PASS  windows")
    out(f"      {len(rows)} windows listed; Notepad is number {row['n']}, "
        f"{'in front' if row['front'] else 'not in front'}")
    out(f"      Hands off the mouse and keyboard; starting in {base.HANDS_OFF} s.")
    time.sleep(base.HANDS_OFF)
    if not row["front"] and report.step("front (Notepad was not in front)",
                                        lambda: drive.front(code, row["n"])) is None:
        return
    start = look("start")
    if start is None:
        return
    out(f"      the front window is the check's Notepad, size {start['size']}")
    x, y = start["size"][0] // 2, start["size"][1] // 2

    # 2. Click and wheel, through the driving code.
    clicked = report.step("click (text area)", lambda: drive.click(code, x, y))
    if clicked is not None:
        out(f"      clicked a control of role {clicked['control']['role']}")
    before = look("before scrolling")
    moves = []
    for amount in (-3, 3):
        if before is None or report.step(f"scroll {amount:+d}", lambda: drive.scroll(code, x, y, amount)) is None:
            break
        after = look(f"after scroll {amount:+d}")
        if after is None:
            break
        moves.append((amount, base.content_shift(before, after)))
        out(f"      amount {amount:+d}: {base._describe(moves[-1][1])}")
        before = after
    measured = [(amount, shift) for amount, shift in moves if shift]
    report.verdict("the wheel moved the page the way the command says",
                   bool(measured) and all((amount < 0) == (shift > 0) for amount, shift in measured),
                   "; ".join(f"{amount:+d}: {base._describe(shift)}" for amount, shift in moves) or "no turn ran")

    # 3. Open a menu by point and, when View is available, toggle and restore the status bar.
    picked = "a click inside the open menu reached its item"
    restored = "the status bar is back as it was"
    strip_tolerance = 0.02
    status_bar = {"left switched": False}

    def open_menu(spot, closed, *, again=False):
        if report.step("click (View again)" if again else "click (a menu button)",
                       lambda: drive.click(code, *spot)) is None:
            return None
        opened = look("menu reopened" if again else "menu open")
        box = changed_box(closed, opened) if opened is not None else None
        visible = box is not None and box[3] - box[1] > 60
        report.verdict("View opened again" if again else "the click opened the menu", visible,
                       f"changed area {box[2] - box[0]} x {box[3] - box[1]}" if box else "nothing changed")
        if not visible:
            close_menu()
            return None
        return box

    def status_item(window, box, spot):
        if look("direct, for the open menu", direct_window=window) is None:
            return None, False
        left, _, right, bottom = box
        width, height = start["size"]
        # Columns just under the menu button first. The changed area can be far wider than the
        # menu (seen on the owner's desktop, 2026-11-28), so its middle may miss the menu.
        columns = []
        for px in (spot[0], spot[0] + 40, spot[0] + 80, (left + right) // 2):
            if 0 <= px < width and px not in columns:
                columns.append(px)
        last = min(height - 1, max(bottom, spot[1] + 300))
        covered = False
        for px in columns:
            for py in range(spot[1] + 6, last, 5):
                try:
                    under = ask("window_probe", window=window, x=px, y=py, popups=True)
                except desktop.DesktopError as exc:
                    covered |= str(exc) == "Refused: The requested point is covered."
                    continue
                if (under.get("name") or "").casefold() == "status bar":
                    return (px, py), False
        return None, covered

    def close_menu():
        if look("before closing the menu") is not None:
            report.step("click (text area, closes the menu)", lambda: drive.click(code, x, y))

    def pick_status_item(item, *, again=False):
        clicked = report.step("click (Status bar again)" if again else "click (Status bar)",
                              lambda: drive.click(code, *item))
        return look("after restoring the status bar" if again else "after picking from the menu") if clicked else None

    listed = report.step("windows (direct, for the menu search)", lambda: ask("windows"))
    target = next((item for item in (listed or {}).get("windows", []) if is_check_window(item)), None)
    if target is not None and look("direct", direct_window=target["window"]) is not None:
        window = target["window"]
        menu = find_menu(lambda px, py: ask("window_probe", window=window, x=px, y=py), start["size"])
        closed = look("menu closed")
        if menu is None or closed is None:
            out("SKIP  no File, Edit or View menu button found by point; the menu steps are skipped")
        else:
            name, spot = menu
            box = open_menu(spot, closed)
            if name != "view":
                skip("picking from a menu", "the View menu button was not found")
                if box is not None:
                    close_menu()
            elif box is not None:
                item, covered = status_item(window, box, spot)
                if item is None:
                    if covered:
                        report.verdict(picked, False, "the bridge refused points in the open menu as covered")
                    else:
                        skip("picking from a menu", "the Status bar item was not found")
                    close_menu()
                else:
                    status_bar["left switched"] = True  # until the way back is verified
                    changed = pick_status_item(item)
                    difference = status_bar_difference(closed, changed) if changed is not None else None
                    toggled = difference is not None and difference > strip_tolerance
                    report.verdict(picked, toggled, "bottom strip changed" if toggled else "no change verified")
                    if toggled:
                        box = open_menu(spot, changed, again=True)
                        item, _ = status_item(window, box, spot) if box is not None else (None, False)
                        back = pick_status_item(item, again=True) if item is not None else None
                        difference = status_bar_difference(closed, back) if back is not None else None
                        is_back = difference is not None and difference <= strip_tolerance
                        status_bar["left switched"] = not is_back
                        report.verdict(restored, is_back,
                                       "compared with the first screenshot's bottom strip"
                                       if difference is not None else "restoration could not be verified")
                        if box is not None and back is None:
                            close_menu()
                    elif changed is None:
                        close_menu()

    if status_bar["left switched"]:
        out("NOTE  the status bar of that Notepad may be left switched; View > Status bar puts it back")

    # 4. Switching windows: Character Map to the front, then Notepad back.
    open_program("charmap")
    other, deadline = None, time.monotonic() + 10
    while other is None and time.monotonic() < deadline:
        time.sleep(0.5)
        rows, row = numbered(quiet=True)
        if rows is None:
            return
        other = next((item for item in rows if is_charmap(item)), None)
    if other is None:
        skip("switching windows", "Character Map did not appear in the window list")
    else:
        if other["front"]:
            out("      Character Map took the front by itself")
        elif report.step("front (bring Character Map forward)", lambda: drive.front(code, other["n"])) is not None:
            shot = look("Character Map", notepad=False)
            if shot is not None:
                report.verdict("Character Map came to the front", is_charmap(shot),
                               f"the new screenshot shows program {shot['app'] or '?'}")
        rows, row = numbered()
        if rows is None:
            return
        if row is None:
            report.verdict("Notepad showing the check file is still listed", False, "it is gone from the list")
        elif row["front"]:
            skip("bringing Notepad back", "Notepad never left the front")
        elif report.step("front (bring Notepad back)", lambda: drive.front(code, row["n"])) is not None:
            try:
                drive.click(code, x, y)
                report.verdict("a click needs a new screenshot after switching windows", False,
                               "the click went through")
            except ComputerError:
                report.verdict("a click needs a new screenshot after switching windows", True, "refused")
            if look("after bringing Notepad forward") is not None:
                report.verdict("Notepad is in front again", True, "the new screenshot shows it")

    # 5. The action log, and stopping.
    actions = [record for record in records if "stage" not in record]
    starts = Counter(record["id"] for record in actions if record["state"] == "start")
    outcomes = Counter(record["id"] for record in actions if record["state"] in ("done", "refused", "failed"))
    report.verdict("every action was logged before and after",
                   bool(starts) and starts == outcomes and all(count == 1 for count in starts.values()),
                   f"{len(starts)} started actions, {len(outcomes)} outcomes, "
                   f"{len(records) - len(actions)} failures before start")
    drive.stop("check finished")
    try:
        drive.screenshot(code)
        report.verdict("after stop the code no longer works", False, "a screenshot was returned")
    except ComputerError:
        report.verdict("after stop the code no longer works", True, "refused")


def main():
    from jarvis.desktop_setup import _win_path

    prefix = base._bridge_dir()
    session = desktop.DesktopSession(0)
    session.start()
    log_path = Path(tempfile.gettempdir()) / "computer_live_smoke_bridge.log"
    log = open(log_path, "w")
    proc = subprocess.Popen(
        [str(prefix / "venv/Scripts/python.exe"), _win_path(str(ROOT / "windows/bridge.py")),
         "127.0.0.1", str(session.bound_port)], stdout=log, stderr=subprocess.STDOUT)
    report, records = base.Report(), []
    drive = ComputerDrive(session, enabled=lambda: True, log=records.append)

    def ask(op, **fields):
        return session.request(op, require_pair=True, scope=RAW_SCOPE, timeout=30, hud_sensitive=None, **fields)

    def open_program(name):
        command = ([base.NOTEPAD, _win_path(str(base._scroll_file(prefix)))] if name == "notepad" else [CHARMAP])
        subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    try:
        if not session.wait_for_bridge(20):
            print(f"FAIL  the Windows bridge did not connect and pair. Its output: {log_path}")
            return 1
        skipped = check(drive, drive.start(), ask, report, open_program, records)
    finally:
        drive.stop("check ended")
        session.stop()
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()
        print(f"Bridge output saved to {log_path}")
    if report.failed:
        print(f"\n{len(report.failed)} step(s) failed:")
        for name in report.failed:
            print(f"  - {name}")
        return 1
    if skipped:
        print(f"\nEvery step that ran passed. Not tested: {'; '.join(skipped)}.")
    else:
        print("\nAll steps passed: screenshots, clicks, the wheel and switching windows work "
              "through the driving code.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
