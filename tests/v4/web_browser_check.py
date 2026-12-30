"""The HUD page in a real browser: the real server and state behind it, a fake command, and the page's own policy in force.

One class runs alone with `python tests/v4/web_browser_check.py Offline`. Skipped where Playwright or its Chromium is missing.
"""

import asyncio
import base64
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
from types import SimpleNamespace
import unittest

try:
    from playwright.sync_api import Error as BrowserError, expect, sync_playwright
except ImportError:
    raise unittest.SkipTest("Playwright isn't installed, so the HUD page was not tried in a browser.") from None

from jarvis.v4.settings import Settings
from jarvis.v4.state import Hub
from jarvis.v4.web import Web

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from v4_hud_demo import Demo  # noqa: E402

WIDE, NARROW = (980, 860), (380, 860)
QUESTION = "Should the switch follow the system setting when nothing was chosen?"
# Everything the announcer was given, and every breach of the page's policy.
WATCH = """
window.said = []; window.breaches = [];
addEventListener("securitypolicyviolation", (e) => breaches.push(e.violatedDirective));
addEventListener("DOMContentLoaded", () => new MutationObserver((all) => {
  for (const change of all) for (const node of change.addedNodes) said.push(node.textContent);
}).observe(document.getElementById("announce"), { childList: true }));
"""
# Whether the first element hides any part of a control that can be pressed.
COVERED = """(top) => {
  const a = top.getBoundingClientRect();
  return [...document.querySelectorAll("button, input, select, summary")]
    .filter((n) => !n.disabled && n.checkVisibility()).filter((n) => {
      const b = n.getBoundingClientRect();
      return a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom;
    }).map((n) => n.textContent || n.id);
}"""
IN_VIEW = """(node) => {
  const a = node.getBoundingClientRect();
  const hit = document.elementFromPoint(a.left + a.width / 2, a.top + a.height / 2);
  return a.top >= 0 && a.bottom <= innerHeight && (node === hit || node.contains(hit));
}"""


class Page(unittest.TestCase):
    __test__ = False

    @classmethod
    def setUpClass(cls):
        playwright = sync_playwright().start()
        cls.addClassCleanup(playwright.stop)
        try:
            cls.browser = playwright.chromium.launch(args=["--disable-gpu"])
        except BrowserError as error:
            raise unittest.SkipTest("Playwright's Chromium isn't installed (`playwright install chromium`).") from error
        cls.addClassCleanup(cls.browser.close)
        cls.loop = asyncio.new_event_loop()
        thread = Thread(target=cls.loop.run_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(thread.join, 5)
        cls.addClassCleanup(cls.loop.call_soon_threadsafe, cls.loop.stop)

    def setUp(self):
        temp = TemporaryDirectory(prefix="v4-page-")
        self.addCleanup(temp.cleanup)
        self.s = Settings(Path(temp.name), Path(temp.name) / "link", hud_port=0)
        self.hub = Demo(self.s).hub
        self.asked = []
        self.slow = False                   # keeps commands waiting while it is true
        self.answer = lambda op, **fields: {"ok": True, "message": "Done."}
        self.web = self.serve()

    def serve(self, *, port=0, key=None):
        async def command(op, **fields):
            self.asked.append((op, fields))
            while self.slow:
                await asyncio.sleep(0.01)
            return self.answer(op, **fields)

        web = Web(SimpleNamespace(hub=self.hub, command=command, s=self.s), port=port)
        web._key = key or web._key
        self.assertTrue(self.run_on_loop(web.start()))
        self.addCleanup(lambda: self.run_on_loop(web.close()))
        if key:
            web.url = web.url.partition("#")[0] + "#k=" + key
        return web

    def run_on_loop(self, coroutine):
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result(10)

    def open(self, size=WIDE, *, clock=False):
        context = self.browser.new_context(viewport={"width": size[0], "height": size[1]}, reduced_motion="reduce")
        self.addCleanup(context.close)
        self.page = context.new_page()
        self.page.set_default_timeout(8000)
        errors = []
        self.page.on("pageerror", lambda error: errors.append(str(error)))
        self.page.add_init_script(WATCH)
        if clock:
            self.page.clock.install()
        self.page.goto(self.web.url)
        expect(self.page.locator("#state")).not_to_have_text("Connecting…")
        self.addCleanup(self.sound, self.page, errors)
        return self.page

    def sound(self, page, errors):
        self.assertEqual(errors, [])
        self.assertEqual(page.evaluate("breaches"), [])

    def resize(self, width):
        """Wait until the page has put its parts in the order for this width."""
        self.page.set_viewport_size({"width": width, "height": 860})
        self.page.wait_for_function("(name) => document.querySelector('main').firstElementChild.classList.contains(name)",
                                    arg="talk" if width >= 860 else "side")

    def change(self, section, ident, **fields):
        self.hub.set(section, [{**row, **fields} if row["id"] == ident else row for row in self.hub.get(section)])

    def drop(self, section, ident):
        self.hub.set(section, [row for row in self.hub.get(section) if row["id"] != ident])

    def heard(self, words, times=1):
        """Wait until the announcer was given these words this many times."""
        self.page.wait_for_function("([words, times]) => said.filter((h) => h.includes(words)).length >= times", arg=[words, times])
        self.assertEqual(len([said for said in self.page.evaluate("said") if words in said]), times, words)

    def settled(self):
        """Wait until the page shows everything the hub holds, by a change only this looks at."""
        mark = f"Mark {time.monotonic_ns()}"
        self.hub.line("you", mark, via="typed")
        expect(self.page.locator(".line", has_text=mark)).to_be_visible()

    def needs(self, title):
        return self.page.locator("#needs article", has_text=title)

    def running(self, title):
        return self.page.locator("#running").get_by_role("article", name=title)

    def focus(self):
        return self.page.evaluate("document.activeElement.id || document.activeElement.textContent || document.activeElement.tagName")

    def focused_on(self, ident):
        self.page.wait_for_function("(id) => document.activeElement.id === id", arg=ident)

    def go_offline(self):
        port = self.page.evaluate("Number(location.port)")
        self.run_on_loop(self.web.close())
        expect(self.page.locator("#banner")).to_contain_text("Jarvis isn't running")
        return port

    def come_back(self, port):
        self.web = self.serve(port=port, key=self.web._key)
        expect(self.page.locator("#banner")).to_be_hidden()


class Policy(Page):
    __test__ = True

    def test_the_pages_own_policy_is_in_force(self):
        page = self.open()
        page.evaluate("""() => { const s = document.createElement("script"); s.textContent = "window.ran = 1"; document.body.append(s); }""")
        page.wait_for_function("() => breaches.length > 0")
        self.assertIsNone(page.evaluate("window.ran ?? null"))
        page.evaluate("breaches.length = 0")

    def test_words_are_shown_as_words(self):
        page = self.open()
        self.hub.line("you", "<img src=x onerror=boom()><b>bold</b>")
        expect(page.locator(".line").last).to_contain_text("<b>bold</b>")
        self.assertEqual(page.locator("img").count(), 0)


class Announcer(Page):
    """A1: what a screen reader is told."""
    __test__ = True

    def test_nothing_old_is_said_on_the_first_load_or_after_a_reconnect(self):
        page = self.open()
        self.settled()
        self.assertEqual(page.evaluate("said"), [])
        port = self.go_offline()
        self.change("jobs", "J1", state="needs-you", question="New while away?")
        self.come_back(port)
        self.heard("New while away?")
        self.assertEqual(len(page.evaluate("said")), 1)

    def test_several_at_once_are_all_said(self):
        self.open()
        with self.hub._changed:         # one news for the page, not three
            self.hub.set("approvals", [*self.hub.get("approvals"),
                                       {"id": "A2", "summary": "Move two files", "expiresAt": time.time() + 200}])
            self.change("jobs", "J1", state="needs-you", question="Which font?")
            self.hub.set("reports", [*self.hub.get("reports"), {"id": "R2", "job": "J4", "heard": False, "at": 1, "text": "All green."}])
        self.heard("needs your approval: Move two files")
        self.heard("Question about Fix the chart labels: Which font?")
        self.heard("New report: All green.")

    def test_a_job_that_waits_without_a_question_is_said(self):
        self.open()
        self.change("jobs", "J1", state="needs-you")
        self.heard("Question about Fix the chart labels: Its thread is waiting for you in T3")

    def test_typed_answers_are_said_spoken_and_partial_ones_are_not(self):
        page = self.open()
        self.hub.update("voice", on=True, state="speaking")
        self.hub.line("jarvis", "Half", id="x1", final=False, via="typed")
        self.hub.line("jarvis", "Said aloud", id="x2")
        self.settled()
        self.hub.line("jarvis", "Half and whole", id="x1", via="typed")
        self.heard("Jarvis: Half and whole")
        self.hub.line("jarvis", "Half and whole", id="x3", via="typed")     # the same words twice
        self.heard("Jarvis: Half and whole", 2)
        self.hub.update("voice", speakerMuted=True)
        self.hub.line("jarvis", "Written only", id="x4")
        self.heard("Jarvis: Written only")
        words = page.evaluate("said")
        self.assertFalse([w for w in words if "aloud" in w or w == "Jarvis: Half"], words)

    def test_voice_mic_and_errors_are_said_and_passing_states_are_not(self):
        page = self.open()
        self.hub.update("voice", on=True, state="starting")
        self.heard("Voice is on.")
        for state in ("ready", "listening", "working", "speaking"):
            self.hub.update("voice", state=state)
            self.settled()
        self.hub.update("voice", micMuted=True)
        self.heard("Mic muted.")
        self.hub.update("voice", micMuted=False)
        self.heard("Mic unmuted.")
        self.hub.update("voice", state="error", note="The helper is gone.")
        self.heard("Voice has a problem. The helper is gone.")
        self.hub.update("voice", on=False, state="off", note="")
        self.heard("Voice is off.")
        self.assertEqual(len(page.evaluate("said")), 5)


class Offline(Page):
    __test__ = True

    def test_old_news_never_looks_live_and_reconnects(self):
        self.hub.update("voice", on=True, state="listening", note="A note")
        self.hub.set("desktop", {"watching": True, "app": "Code", "title": "chart.py"})
        self.hub.line("you", "half a sen", final=False)
        page = self.open()
        expect(page.locator("#sees")).to_have_text("Sees Code: chart.py")
        page.locator("#mic").focus()
        port = self.go_offline()
        expect(page.locator("#banner")).to_contain_text("Showing what was last received at")
        expect(page.locator("#state")).to_have_text("Not connected")
        for gone in ("#note", "#sees"):
            expect(page.locator(gone)).to_have_text("")
        expect(page.locator(".countdown")).to_be_hidden()
        expect(page.locator(".line.partial")).to_be_hidden()
        expect(page.locator("#want")).to_be_hidden()
        for control in ("voice", "mic", "speaker", "hush"):         # kept, so nothing jumps, but off
            expect(page.locator("#" + control)).to_be_visible()
            expect(page.locator("#" + control)).to_be_disabled()
        self.assertEqual(self.focus(), "state")
        self.come_back(port)
        expect(page.locator("#state")).to_have_text("Listening")
        expect(page.locator("#mic")).to_be_enabled()

    def test_it_can_still_be_read(self):
        """A2: every word measured against the lightest pixel behind it."""
        self.change("jobs", "J4", state="failed")
        for size in ((380, 1800), (980, 1400)):
            page = self.open(size)
            self.go_offline()
            page.locator("#done").evaluate("(node) => { node.open = true; }")
            shots = []
            for hide in ("-webkit-text-fill-color: transparent", "-webkit-text-fill-color: transparent; visibility: hidden"):
                page.evaluate("(css) => { document.querySelector('main').style.cssText = css; }", hide)
                shots.append(base64.b64encode(page.screenshot()).decode())
            page.evaluate("document.querySelector('main').style.visibility = ''")
            found = page.evaluate("""async (shots) => {
              const [over, under] = await Promise.all(shots.map(async (data) => {
                const image = new Image(); image.src = "data:image/png;base64," + data; await image.decode();
                const c = document.createElement("canvas"); c.width = image.width; c.height = image.height;
                const ctx = c.getContext("2d"); ctx.drawImage(image, 0, 0); return ctx;
              }));
              const light = (rgb) => rgb.map((v) => v / 255).map((v) => v <= .04045 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4)
                .reduce((sum, v, i) => sum + v * [.2126, .7152, .0722][i], 0);
              const main = document.querySelector("main"), dim = Number(getComputedStyle(main).opacity), found = [];
              const walk = document.createTreeWalker(main, NodeFilter.SHOW_TEXT);
              while (walk.nextNode()) {
                const node = walk.currentNode, box = document.createRange();
                box.selectNodeContents(node);
                const r = box.getBoundingClientRect();
                if (!node.textContent.trim() || !r.width || !node.parentElement.checkVisibility() || r.bottom > innerHeight
                    || node.parentElement.closest("button, select")) continue;
                const ink = getComputedStyle(node.parentElement).color.match(/[\\d.]+/g).slice(0, 3).map(Number);
                const at = [r.left, r.top, r.width, r.height].map(Math.round);
                const a = over.getImageData(...at).data, b = under.getImageData(...at).data;
                let worst = 99;
                for (let i = 0; i < a.length; i += 4) {
                  const words = light(ink.map((v, k) => v * dim + b[i + k] * (1 - dim))), back = light([a[i], a[i + 1], a[i + 2]]);
                  worst = Math.min(worst, (words + .05) / (back + .05));
                }
                found.push([worst, node.textContent.slice(0, 40)]);
              }
              return found.sort((x, y) => x[0] - y[0]);
            }""", shots)
            self.assertGreater(len(found), 15)
            self.assertGreaterEqual(found[0][0], 4.5, (size, found[:3]))
            self.web = self.serve()


class TopBar(Page):
    __test__ = True

    def test_muting_keeps_saying_what_jarvis_is_doing(self):
        page = self.open()
        for state, words in (("speaking", "Speaking · mic muted"), ("working", "Working · mic muted"),
                             ("listening", "Mic muted. Nothing is heard."), ("ready", "Mic muted. Nothing is heard.")):
            self.hub.update("voice", on=True, state=state, micMuted=True)
            expect(page.locator("#state")).to_have_text(words)

    def test_the_voice_controls_show_only_while_voice_is_on(self):
        page = self.open()
        expect(page.locator("#state")).to_have_text("Voice is off. Nothing is listening.")
        for control in ("mic", "speaker", "hush"):
            expect(page.locator("#" + control)).to_be_hidden()
        self.hub.update("voice", on=True, state="ready")
        for control in ("mic", "speaker", "hush"):
            expect(page.locator("#" + control)).to_be_visible()

    def test_stop_talking_works_only_while_he_talks(self):
        """A17."""
        page = self.open()
        self.hub.update("voice", on=True, state="speaking")
        expect(page.locator("#hush")).to_be_enabled()
        page.locator("#hush").focus()
        self.hub.update("voice", state="ready")
        expect(page.locator("#hush")).to_be_disabled()
        self.focused_on("state")

    def test_the_voice_buttons_report_only_what_went_wrong(self):
        page = self.open()
        self.answer = lambda op, on: self.hub.update("voice", on=on, state="ready") or {"ok": True, "message": "Voice is starting."}
        page.locator("#voice").click()
        expect(page.locator("#voice")).to_have_text("Turn voice off")
        expect(page.locator("#voice")).to_be_enabled()
        expect(page.locator("#top-said")).to_have_text("")
        self.answer = lambda op, **_: {"ok": False, "message": "The mic is gone."}
        page.locator("#mic").click()
        expect(page.locator("#top-said")).to_have_text("The mic is gone.")

    def test_what_is_muted_is_marked_without_a_pressed_state(self):
        """A8."""
        page = self.open()

        def look(ident):
            return page.locator("#" + ident).evaluate("(node) => getComputedStyle(node).borderTopColor")

        marked = look("voice")                          # "Turn voice on"
        self.hub.update("voice", on=True, state="ready", micMuted=True)
        expect(page.locator("#mic")).to_have_text("Unmute mic")
        self.assertEqual(look("mic"), marked)
        self.assertNotEqual(look("voice"), marked)      # "Turn voice off"
        self.assertEqual(look("voice"), look("speaker"))
        self.assertEqual(page.locator("[aria-pressed]").count(), 0)

    def test_messages_cover_nothing_that_can_be_pressed(self):
        """A3."""
        long = "That didn't reach Jarvis. Check the list before trying again."
        self.answer = lambda op, **_: {"ok": True, "message": long}
        for voice in (True, False):
            self.hub.update("voice", on=voice, state="speaking" if voice else "off")
            page = self.open()
            for width in (380, 860, 980, 1280, 1600):
                with self.subTest(width=width, voice=voice):
                    self.resize(width)
                    page.evaluate("scrollTo(0, 0)")
                    expect(page.locator("#bar")).to_be_hidden()
                    page.locator("#needs").get_by_text("Withdraw").evaluate("(node) => node.click()")
                    expect(page.locator("#toast")).to_have_text(long)
                    self.assertEqual(page.locator("#toast").evaluate(COVERED), [])
                    self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
                    expect(page.locator("#needs").get_by_text("Withdraw")).to_be_enabled()


class NeedsYou(Page):
    __test__ = True

    def test_a_job_that_asks_is_shown_once_and_can_be_stopped_there(self):
        page = self.open()
        expect(page.get_by_text("Add a theme switch to the settings page", exact=True)).to_have_count(1)
        card = self.needs(QUESTION)
        card.get_by_role("button", name="Stop", exact=True).click()
        card.get_by_role("button", name="Yes, stop it").click()
        expect(card.locator(".said")).to_have_text("Done.")
        self.assertEqual(self.asked, [("stop", {"id": "J3"})])

    def test_reports_are_news_and_not_counted_as_decisions(self):
        page = self.open()
        expect(page).to_have_title("(2) Jarvis")
        self.hub.set("approvals", [])
        self.change("jobs", "J3", state="running", question="")
        expect(page).to_have_title("Jarvis")
        expect(page.locator("#needs-h")).to_have_text("New reports")

    def test_the_way_back_when_it_is_out_of_sight(self):
        """A4."""
        for size, button in (((980, 500), "#want"), (NARROW, "#bar-want")):
            with self.subTest(size=size):
                page = self.open(size)
                expect(page.locator(button)).to_be_hidden()
                page.locator("#settings").evaluate("(node) => node.scrollIntoView({ block: 'end' })")
                expect(page.locator(button)).to_be_visible()
                expect(page.locator(button)).to_have_text("2 need you")
                self.drop("approvals", "A1")
                expect(page.locator(button)).to_have_text("1 needs you")
                expect(page).to_have_title("(1) Jarvis")
                page.locator(button).click()
                self.assertEqual(self.focus(), "needs-h")
                self.assertTrue(page.locator("#needs-h").evaluate(IN_VIEW))
                expect(page.locator(button)).to_be_hidden()
                page.locator("#settings").evaluate("(node) => node.scrollIntoView({ block: 'end' })")
                expect(page.locator(button)).to_be_visible()
                self.change("jobs", "J3", state="running", question="")     # only a report is left
                expect(page.locator(button)).to_be_hidden()
                self.hub = Demo(self.s).hub
                self.web = self.serve()

    def test_the_last_minute_is_marked_said_once_and_then_over(self):
        """A5."""
        self.change("approvals", "A1", expiresAt=time.time() + 75)
        page = self.open(clock=True)
        card = self.needs("Send the drafted message")
        time_left, before = card.locator(".countdown"), "(node) => parseFloat(getComputedStyle(node).fontSize)"
        small = time_left.evaluate(before)
        page.clock.fast_forward(20_000)
        self.heard("Less than a minute left to decide: Send the drafted message")
        self.assertGreater(time_left.evaluate(before), small)
        expect(time_left).to_have_css("color", "rgb(251, 191, 36)")
        page.clock.fast_forward(5_000)
        self.heard("Less than a minute left")
        page.clock.fast_forward(60_000)
        expect(card.locator(".status")).to_have_text("Expired")
        expect(card.get_by_role("button", name="Open approval page")).to_be_disabled()
        self.settled()
        expect(card.get_by_role("button", name="Open approval page")).to_be_disabled()
        expect(card.get_by_role("button", name="Withdraw")).to_be_enabled()

    def test_an_approval_that_expired_is_not_counted_any_more(self):
        self.change("approvals", "A1", expiresAt=time.time() + 15)
        page = self.open((980, 500), clock=True)
        page.locator("#settings").evaluate("(node) => node.scrollIntoView({ block: 'end' })")
        expect(page.locator("#want")).to_have_text("2 need you")
        page.clock.fast_forward(20_000)         # before the page draws everything again by itself
        expect(page).to_have_title("(1) Jarvis")
        expect(page.locator("#want")).to_have_text("1 needs you")
        self.change("jobs", "J3", state="running", question="")
        expect(page).to_have_title("Jarvis")
        expect(page.locator("#want")).to_be_hidden()
        expect(page.locator("#bar-want")).to_be_hidden()
        expect(page.locator("#needs-h")).to_have_text("New reports")
        expect(self.needs("Send the drafted message").locator(".status")).to_have_text("Expired")
        self.change("reports", "R1", heard=True)
        expect(page.locator("#needs-h")).to_have_text("Nothing needs you")

    def test_an_approval_that_was_expired_when_the_page_opened_is_not_announced(self):
        page = self.open()
        self.hub.set("approvals", [{"id": "A2", "summary": "Too late", "expiresAt": time.time() - 5},
                                   {"id": "A3", "summary": "No end is known", "expiresAt": None}])
        self.heard("needs your approval: No end is known")
        expect(page).to_have_title("(2) Jarvis")
        self.assertNotIn("Too late", " ".join(page.evaluate("said")))
        expect(self.needs("No end is known").get_by_role("button", name="Open approval page")).to_be_enabled()

    def test_cards_and_their_buttons_say_what_they_are_about(self):
        """A9."""
        page = self.open()
        for title, buttons in (("Send the drafted message to user@example.com", ("Open approval page", "Withdraw")),
                               ("Add a theme switch to the settings page", ("Reply", "Stop", "Open in T3")),
                               ("Fix the chart labels", ("Stop", "Steer", "Open in T3"))):
            card = page.get_by_role("article", name=title)
            for name in buttons:
                expect(card.get_by_role("button", name=name, exact=True)).to_have_accessible_description(title)
        expect(self.needs(QUESTION).get_by_text("J3 · fixture-app")).to_be_visible()
        card = self.running("Fix the chart labels")
        card.get_by_role("button", name="Stop").click()
        expect(card.get_by_text("Stop “Fix the chart labels”?")).to_be_visible()
        for name in ("Yes, stop it", "Keep it running"):
            expect(card.get_by_role("button", name=name)).to_have_accessible_description("Fix the chart labels")


class Finished(Page):
    __test__ = True

    def test_a_request_that_ended_well_is_only_in_the_conversation(self):
        page = self.open()
        task = Demo._task
        self.hub.set("tasks", [task("T1", "desk", "Open the notes", "done"), task("T2", "desk", "Move the file", "failed"),
                               task("T3", "desk", "Read it out", "stopped"), task("M1", "manager", "Fix the labels", "done")])
        self.settled()
        expect(page.locator("#done-h")).to_have_text("Finished (4)")
        page.locator("#done-h").click()
        self.assertEqual(page.locator("#finished .title").all_text_contents(),
                         ["Fix the labels", "Read it out", "Move the file", "Update the example README"])
        self.hub.set("jobs", [])
        self.hub.set("tasks", [task("T1", "desk", "Open the notes", "done")])
        expect(page.locator("#done")).to_be_hidden()

    def test_words_he_is_typing_to_a_request_stay_when_it_ends(self):
        self.open()
        self.hub.set("tasks", [Demo._task("T1", "desk", "Open the notes", "working")])
        card = self.running("Open the notes")
        card.get_by_role("button", name="Steer").click()
        box = card.get_by_role("textbox")
        box.fill("the blue ones")
        self.change("tasks", "T1", state="done")
        self.settled()
        expect(box).to_have_value("the blue ones")
        box.fill("")
        box.press("Escape")
        self.settled()
        expect(card).to_have_count(0)


class Focus(Page):
    """A6 and A7: where the keyboard is."""
    __test__ = True

    def test_a_card_that_goes_away_hands_the_focus_to_its_heading(self):
        page = self.open()

        def withdraw(op, id):
            self.drop("approvals", id)
            return {"ok": True, "message": "Withdrawn."}

        self.answer = withdraw
        self.needs("Send the drafted").get_by_role("button", name="Withdraw").press("Enter")
        self.focused_on("needs-h")
        expect(page.locator("#toast")).to_have_text("Withdrawn.")
        self.needs(QUESTION).get_by_role("button", name="Open in T3").focus()
        self.change("jobs", "J3", state="running", question="")
        self.focused_on("needs-h")
        self.answer = lambda op, id: self.change("reports", id, heard=True) or {"ok": True, "message": "Read."}
        self.needs("The README update").get_by_role("button", name="Mark as read").press("Enter")
        expect(page.locator("#needs")).to_be_hidden()
        self.focused_on("words")

    def test_a_stop_and_an_end_leave_the_focus_on_running(self):
        self.open()
        self.answer = lambda op, id: self.change("jobs", id, stopAsked=True) or {"ok": True, "message": "Stop asked."}
        card = self.running("Fix the chart labels")
        card.get_by_role("button", name="Stop").press("Enter")
        self.assertEqual(self.focus(), "Keep it running")
        card.get_by_role("button", name="Keep it running").press("Escape")
        self.assertEqual(self.focus(), "Stop")
        card.get_by_role("button", name="Stop").press("Enter")
        card.get_by_role("button", name="Yes, stop it").press("Enter")
        expect(card.get_by_text("Stop asked.")).to_be_visible()
        self.focused_on("run-h")
        self.running("Review the chart fix").get_by_role("button", name="Steer").focus()
        self.change("jobs", "J2", state="finished")
        self.focused_on("run-h")

    def test_it_stays_where_he_has_gone_meanwhile(self):
        page = self.open()
        self.slow = True
        self.running("Fix the chart labels").get_by_role("button", name="Open in T3").click()
        page.locator("#words").focus()
        self.slow = False
        expect(self.running("Fix the chart labels").locator(".said")).to_have_text("Done.")
        self.assertEqual(self.focus(), "words")

    def tab_order(self, page):
        page.evaluate("document.activeElement.blur()")
        places = []
        for _ in range(40):
            page.keyboard.press("Tab")
            here = page.evaluate("""() => { const n = document.activeElement;
              return n.id === "words" ? "words" : (n.closest("#needs, .run, #settings, .talk, #top") || {}).className || ""; }""")
            if not here:
                break
            if here not in places:
                places.append(here)
        return [place.replace("pane ", "") for place in places]

    def test_tab_follows_what_is_on_the_screen(self):
        self.assertEqual(self.tab_order(self.open(WIDE)), ["top", "talk", "words", "needs", "run", "set"])
        self.resize(380)
        self.assertEqual(self.tab_order(self.page), ["top", "needs", "run", "talk", "words", "set"])

    def test_a_new_layout_keeps_the_focus_and_what_was_typed(self):
        page = self.open(WIDE)
        page.locator("#words").fill("to Jarvis")
        box = self.needs(QUESTION).get_by_role("textbox")
        box.fill("a reply")
        for width in (380, 980, 380):
            self.resize(width)
            expect(box).to_be_focused()
            expect(box).to_have_value("a reply")
            expect(page.locator("#words")).to_have_value("to Jarvis")


class Messages(Page):
    """A10: how long an answer stays."""
    __test__ = True

    def test_what_went_wrong_stays_until_the_next_action_and_good_news_goes(self):
        page = self.open(clock=True)
        card = self.running("Fix the chart labels")
        said, press = card.locator(".said"), card.get_by_role("button", name="Open in T3")
        self.answer = lambda op, **_: {"ok": False, "message": "No page."}
        press.click()
        expect(said).to_have_text("No page.")
        page.clock.fast_forward(30_000)
        self.settled()
        expect(said).to_have_text("No page.")
        self.slow = True
        press.click()
        expect(said).to_have_text("")
        self.answer = lambda op, **_: {"ok": True, "message": "Opened."}
        self.slow = False
        expect(said).to_have_text("Opened.")
        page.clock.fast_forward(8_100)
        expect(said).to_have_text("")


class Replies(Page):
    """A11 to A13: words that are half written, or just sent."""
    __test__ = True

    def reply(self, words):
        box = self.needs("Add a theme switch").get_by_role("textbox")
        box.fill(words)
        return box

    def test_a_changed_question_is_pointed_out_before_the_answer_goes(self):
        self.open()
        box, card = self.reply("Yes"), self.needs("Add a theme switch")
        self.change("jobs", "J3", question="Remove the old switch?")
        expect(card.get_by_text("The question changed.")).to_be_visible()
        expect(box).to_have_value("Yes")
        box.press("Enter")
        expect(card.get_by_text("Press Reply again to send this answer.")).to_be_visible()
        self.settled()
        self.assertEqual(self.asked, [])
        box.press("Enter")
        expect(box).to_have_value("")
        self.assertEqual(self.asked, [("steer", {"id": "J3", "text": "Yes"})])
        expect(card.get_by_text("The question changed.")).to_have_count(0)

    def test_an_empty_box_has_nothing_to_hold_back(self):
        self.open()
        self.change("jobs", "J3", question="Remove the old switch?")
        expect(self.needs("Remove the old switch?")).to_be_visible()
        self.reply("No").press("Enter")
        expect(self.page.locator("#toast")).to_have_text("Done.")
        self.assertEqual(self.asked, [("steer", {"id": "J3", "text": "No"})])

    def test_an_answered_question_goes_and_the_news_stays(self):
        page = self.open()

        def answered(op, id, text):
            self.change("jobs", id, state="running", question="")
            return {"ok": True, "message": "Passed on."}

        self.answer, self.slow = answered, True
        page.evaluate("""() => { window.texts = [];
          new MutationObserver(() => texts.push(document.getElementById("needs-list").textContent))
            .observe(document.getElementById("needs-list"), { subtree: true, childList: true, characterData: true }); }""")
        self.reply("Yes").press("Enter")
        self.slow = False
        expect(self.needs("Add a theme switch")).to_have_count(0)
        expect(page.locator("#toast")).to_have_text("Passed on.")
        self.focused_on("needs-h")
        self.assertFalse([text for text in page.evaluate("texts") if "no longer open" in text])

    def test_a_question_that_closes_by_itself_keeps_only_a_card_with_words_in_it(self):
        self.open()
        box = self.reply("Half an ans")
        self.change("jobs", "J3", state="running", question="")
        expect(self.needs("This question is no longer open.")).to_be_visible()
        expect(box).to_be_focused()
        box.fill("")
        self.settled()
        expect(self.needs("Add a theme switch")).to_have_count(0)
        self.focused_on("needs-h")

    def another_service(self):
        """What happens when Jarvis was started again and its window opened from the new one."""
        port = self.go_offline()
        self.hub = Hub()
        self.web = self.serve(port=port)
        self.page.evaluate("(key) => { location.hash = 'k=' + key; }", self.web._key)
        expect(self.page.locator("#idle")).to_be_visible()
        expect(self.page.locator("#running article")).to_have_count(0)

    def test_another_service_never_loses_a_half_written_reply(self):
        page = self.open()
        self.reply("Half an answer")
        self.another_service()
        expect(page.locator("#words")).to_have_value("Half an answer")
        expect(page.locator("#words")).to_be_focused()
        expect(page.locator("#toast")).to_contain_text("in the message box")

    def test_nor_writes_over_what_is_in_the_message_box(self):
        page = self.open()
        card = self.running("Fix the chart labels")
        card.get_by_role("button", name="Steer").click()
        card.get_by_role("textbox").fill("Use blue")
        page.locator("#words").fill("My own words")
        self.another_service()
        expect(page.locator("#words")).to_have_value("My own words")
        expect(page.locator("#toast")).to_contain_text("“Use blue”")


class Reach(Page):
    """A14 to A16: settings and the short bar."""
    __test__ = True

    def test_settings_come_into_view_when_opened(self):
        for size in (WIDE, NARROW):
            with self.subTest(size=size):
                page = self.open(size)
                page.locator("#settings > summary").evaluate("(node) => node.click()")
                expect(page.locator("#manager h3")).to_be_in_viewport(ratio=1)
                self.assertTrue(page.locator("#settings > summary").evaluate(IN_VIEW))

    def test_type_in_the_short_bar_goes_to_the_message_box(self):
        page = self.open(NARROW)
        expect(page.locator("#bar")).to_be_hidden()
        page.evaluate("scrollTo(0, 260)")
        page.locator("#type").click()
        self.assertEqual(self.focus(), "words")
        self.assertTrue(page.locator("#words").evaluate(IN_VIEW))

    def test_models_read_like_names_and_send_their_ids(self):
        page = self.open()
        page.locator("#settings > summary").click()
        self.assertEqual(page.locator("#provider option").all_text_contents(), ["Claude Code", "Codex"])
        page.locator("#provider").select_option(label="Codex")
        page.locator("#model").select_option(label="GPT 6.3 Astra")
        page.get_by_role("button", name="Switch manager").click()
        expect(page.locator("#manager .said")).to_have_text("Done.")
        self.assertEqual(self.asked, [("manager", {"provider": "codex", "model": "gpt-6.3-astra", "effort": "high"})])


if __name__ == "__main__":
    unittest.main()
