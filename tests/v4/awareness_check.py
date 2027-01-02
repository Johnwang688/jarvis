"""The front window follows the owner in silence while voice is awake, and at no other time. Made-up windows, loopback only."""

import asyncio
import json
from pathlib import Path
import re
import unittest

from fake_connector import text
from fake_live import KEY
from jarvis.v4 import awareness
from jarvis.v4.awareness import Awareness
from jarvis.v4.pc import Pc as Looks
from jarvis.v4.prefs import write_key
from jarvis.v4.state import Hub
from service_check import Case as ServiceCase
from voice2_live_check import Case, Link
from voice_local_check import LocalCase
from voice_unit_check import Cloud

EDITOR = {"app": "Code", "title": "chart.py - alpha-app", "project": "alpha-app"}
BROWSER = {"app": "chrome", "title": "Totals - beta-site", "project": "beta-site"}
NOTES = {"app": "notepad", "title": "Shopping", "project": ""}
SILENT = {"watching": True}
OFF = {"watching": False}


def seen(window):
    return {"watching": True, **window}


class Pc:
    """The connector's window list. `front` is what the owner has in front of him."""

    def __init__(self, front=EDITOR):
        self.front, self.calls, self.gate, self.broken = front, [], None, False

    async def call(self, name, arguments, **_more):
        self.calls.append(name)
        front, gate = self.front, self.gate
        if gate is not None:
            await gate.wait()
        if self.broken:
            raise RuntimeError("the PC is away")
        rows = [{"title": "Behind - gamma", "app": "explorer"}]
        if front is not None:
            rows.append({"title": front["title"], "app": front["app"], "front": True})
        return text(rows)

    def eyes(self, hub, **options):
        return Awareness(Looks(self), hub, projects=lambda: ["alpha-app", "beta-site"],
                         **{"every_s": 0.02, "min_gap_s": 0.0, **options})


class Watching:
    """What the tests below share: a PC, and what the HUD is told."""

    def shows(self, window):
        return self.until(lambda: self.hub_.get("desktop") == (seen(window) if window else SILENT), f"{window} in the HUD")

    async def quiet(self):
        """Nothing may be read any more: let a read that is on its way end, then count."""
        await asyncio.sleep(0.05)
        count = len(self.pc.calls)
        await asyncio.sleep(0.2)
        self.assertEqual(len(self.pc.calls), count, "a window was read")


class Alone(Watching, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pc, self.hub_ = Pc(), Hub()
        self.eyes = self.pc.eyes(self.hub_)
        self.addCleanup(self.eyes.stop)

    until = Case.until

    async def test_a_silent_switch_shows_the_new_app_title_and_project(self):
        self.eyes.start()
        for window in (EDITOR, BROWSER, NOTES, EDITOR):
            self.pc.front = window
            await self.shows(window)
        self.assertEqual(set(self.pc.calls), {"list_windows"})

    async def test_no_front_window_clears_the_last_one(self):
        self.eyes.start()
        await self.shows(EDITOR)
        self.pc.front = None
        await self.shows(None)
        self.assertEqual(await self.eyes.line(), "")

    async def test_a_failed_read_clears_and_it_goes_on_looking(self):
        self.eyes.start()
        await self.shows(EDITOR)
        self.pc.broken = True
        await self.shows(None)
        self.pc.broken, self.pc.front = False, BROWSER
        await self.shows(BROWSER)

    async def test_a_read_that_hangs_clears_the_old_title_in_time(self):
        self.addCleanup(setattr, awareness, "READ_TIMEOUT_S", awareness.READ_TIMEOUT_S)
        self.assertLessEqual(awareness.READ_TIMEOUT_S, 3)
        awareness.READ_TIMEOUT_S = 0.1
        self.eyes.start()
        await self.shows(EDITOR)
        self.pc.gate, self.pc.front = asyncio.Event(), BROWSER
        await self.shows(None)
        count = len(self.pc.calls)
        self.pc.gate.set()
        self.pc.gate = None
        await self.shows(BROWSER)       # maybe from a read that was already waiting at the gate
        await self.until(lambda: len(self.pc.calls) > count, "another read")

    async def test_only_a_change_is_news_for_the_hud(self):
        self.eyes.start()
        await self.shows(EDITOR)
        rev, count = self.hub_.snapshot()["rev"], len(self.pc.calls)
        await self.until(lambda: len(self.pc.calls) >= count + 4, "more reads")
        self.assertEqual(self.hub_.snapshot()["rev"], rev)

    async def test_only_the_window_in_front_now_is_kept(self):
        self.eyes.start()
        with self.assertNoLogs(level="DEBUG"):
            for window in (EDITOR, BROWSER, NOTES):
                self.pc.front = window
                await self.shows(window)
        kept = repr({name: value for name, value in vars(self.eyes).items() if name not in ("pc", "projects")})
        kept += repr(vars(self.eyes.pc))
        everything = kept + json.dumps(self.hub_.snapshot())
        for old in (EDITOR, BROWSER):
            self.assertNotIn(old["title"], everything)

    async def test_off_reads_nothing_and_knows_nothing(self):
        await self.quiet()
        self.assertEqual((self.pc.calls, self.hub_.get("desktop")), ([], OFF))
        self.eyes.start()
        await self.shows(EDITOR)
        self.eyes.stop()
        self.assertEqual(self.hub_.get("desktop"), OFF)
        await self.quiet()
        self.assertEqual((self.hub_.get("desktop"), await self.eyes.line()), (OFF, ""))

    async def test_a_late_answer_reaches_neither_off_nor_the_next_start(self):
        self.pc.gate = late = asyncio.Event()
        self.eyes.start()
        await self.until(lambda: self.pc.calls, "a read on its way")
        self.eyes.stop()
        self.pc.gate, self.pc.front = asyncio.Event(), BROWSER
        self.eyes.start()
        late.set()
        await asyncio.sleep(0.1)
        self.assertEqual(self.hub_.get("desktop"), SILENT)
        self.pc.gate.set()
        self.pc.gate = None
        await self.shows(BROWSER)

    async def test_start_twice_and_restart_leave_one_reader(self):
        def readers():
            return [task for task in asyncio.all_tasks() if "Awareness._follow" in repr(task)]

        for _ in range(5):
            self.eyes.start()
            self.eyes.start()
            await asyncio.sleep(0.01)
            self.eyes.stop()
        self.eyes.start()
        await self.shows(EDITOR)
        self.eyes.start()
        self.assertEqual(self.hub_.get("desktop"), seen(EDITOR))    # a second start forgets nothing
        await asyncio.sleep(0.05)
        self.assertEqual(len(readers()), 1)
        self.eyes.stop()
        await self.quiet()
        self.assertEqual(readers(), [])

    async def test_the_everyday_pace_is_calm(self):
        """Each read is a line in the connector's own timing log, which holds twenty thousand of them."""
        eyes = Awareness(self.pc, self.hub_)
        self.assertGreaterEqual(eyes.every_s, 2)
        self.assertLessEqual(eyes.every_s, 3)


class Talking(Watching):
    """`Case`, with real eyes on a made-up PC."""

    async def asyncSetUp(self):
        self.pc = Pc()
        await super().asyncSetUp()

    async def see(self):
        self.hub_ = self.service.hub
        self.service.awareness = self.pc.eyes(self.hub_)
        self.addCleanup(self.service.awareness.stop)


class InTheCloud(Talking, Cloud):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.see()

    async def test_a_silent_switch_costs_no_model_call_and_no_picture(self):
        peer = await self.go()
        await self.shows(EDITOR)
        await asyncio.sleep(0.3)
        before = len(peer.events)
        for window in (BROWSER, NOTES, EDITOR, BROWSER):
            self.pc.front = window
            await self.shows(window)
            await asyncio.sleep(0.15)
        self.assertEqual(peer.events[before:], [])      # nothing was said to GPT-Live
        self.assertEqual((self.service.desk.asked, self.commands), ([], []))
        self.assertEqual(self.service.hub.get("transcript"), [])
        self.assertEqual(set(self.pc.calls), {"list_windows"})
        task = await self.ask(peer, "Zoom in here.")
        self.assertIn(BROWSER["title"], task.context)   # and the next request knows the new window

    async def test_nothing_is_read_before_the_popup_is_there(self):
        class Missing(Link):
            def launch_helper(self):
                self.launched += 1

        def factory(session_factory):
            self.links.append(Missing(session_factory))
            return self.links[-1]

        self.prefs.update(cloudAllowed=True)
        write_key(self.settings, KEY)
        self.voice = self.mode(link_factory=factory)
        self.assertIsNone(await self.voice.start("cloud"))
        self.assertTrue(self.service.hub.get("voice")["on"])
        await self.quiet()
        self.assertEqual((self.pc.calls, self.hub_.get("desktop")), ([], OFF))
        Link.launch_helper(self.link)                   # it comes after all
        await self.quiet()
        await self.hold()                               # and even then only while GPT-Live listens
        await self.shows(EDITOR)

    async def test_it_ends_with_the_popup_and_comes_back_with_it(self):
        await self.go()
        await self.shows(EDITOR)
        self.link.session.detach()
        await self.until(lambda: self.hub_.get("desktop") == OFF, "the end of looking")
        await self.quiet()
        self.pc.front = BROWSER
        Link.launch_helper(self.link)
        await self.hold()
        await self.shows(BROWSER)

    async def test_resting_reads_nothing_until_the_talk_key(self):
        peer = await self.go()
        await self.shows(EDITOR)
        self.clock.ahead += self.prefs.get()["idleSeconds"] + 1
        await self.until(lambda: not peer.open, "the rest")
        self.assertEqual(self.hub_.get("desktop"), OFF)
        await self.quiet()
        self.pc.front = BROWSER
        await self.hold()
        await self.shows(BROWSER)

    async def test_the_daily_limit_ends_it(self):
        peer = await self.go(usdLimit=0.10)
        await self.shows(EDITOR)
        self.clock.ahead += 121
        await self.until(lambda: not peer.open, "the end")
        await self.until(lambda: self.hub_.get("desktop") == OFF, "the end of looking")
        await self.quiet()

    async def test_off_and_on_again(self):
        await self.go()
        await self.shows(EDITOR)
        self.pc.gate = late = asyncio.Event()
        count = len(self.pc.calls)
        await self.until(lambda: len(self.pc.calls) > count, "a read on its way")
        await self.voice.stop()
        self.assertEqual(self.hub_.get("desktop"), OFF)
        late.set()
        self.pc.gate = None
        await self.quiet()
        self.assertEqual(self.hub_.get("desktop"), OFF)
        self.pc.front = BROWSER
        self.assertIsNone(await self.voice.start("cloud"))
        await self.hold()
        await self.shows(BROWSER)

    async def test_off_counts_at_once_while_something_still_holds_the_switch(self):
        await self.go()
        await self.shows(EDITOR)
        async with self.voice._changing:
            stopping = asyncio.create_task(self.voice.stop())
            await asyncio.sleep(0)
            self.assertEqual(self.hub_.get("desktop"), OFF)
            self.voice._helper(True)            # and a pop-up that comes back now changes nothing
            self.assertEqual(self.hub_.get("desktop"), OFF)
        await stopping

    async def test_a_muted_microphone_is_still_voice(self):
        await self.go()
        await self.voice.mute(mic=True)
        self.pc.front = BROWSER
        await self.shows(BROWSER)


class AtHome(Talking, LocalCase):
    """Local voice makes no connection, so only the pop-up says whether it is awake."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.voice.stop()         # `LocalCase` started it with its own stand-in
        await self.see()

    async def test_a_silent_switch_and_the_end(self):
        await self.quiet()
        self.assertEqual(self.pc.calls, [])
        self.assertIsNone(await self.voice.start("local"))
        for window in (EDITOR, BROWSER):
            self.pc.front = window
            await self.shows(window)
        self.assertEqual((self.service.desk.asked, self.live.peers, self.mouth.said), ([], [], []))
        self.link.session.detach()
        await self.until(lambda: self.hub_.get("desktop") == OFF, "the end of looking")
        await self.quiet()
        Link.launch_helper(self.link)
        await self.shows(BROWSER)
        async with self.voice._changing:
            stopping = asyncio.create_task(self.voice.stop())
            await asyncio.sleep(0)
            self.voice._helper(True)
            self.assertEqual(self.hub_.get("desktop"), OFF)
        await stopping
        await self.quiet()


class Whole(ServiceCase):
    """The real service, its real connector client and a made-up connector."""

    async def test_shutdown_ends_a_read_and_a_restart_begins_with_none(self):
        self.fake.replies["list_windows"] = lambda _args: text([{"title": "chart.py", "app": "Code", "front": True}])
        await self.start()
        eyes = self.service.awareness
        eyes.every_s = eyes.min_gap_s = 0.02
        self.assertEqual(self.fake.named("list_windows"), [])
        eyes.start()
        await self.until(lambda: self.service.hub.get("desktop").get("title") == "chart.py", "the window")
        await self.service.close()
        self.assertEqual(self.service.hub.get("desktop"), OFF)
        await asyncio.sleep(0.1)
        count = len(self.fake.named("list_windows"))
        await asyncio.sleep(0.2)
        self.assertEqual(len(self.fake.named("list_windows")), count)
        self.assertEqual([task for task in asyncio.all_tasks() if "Awareness." in repr(task)], [])
        self.assertEqual({call["name"] for call in self.fake.calls} - {"list_windows", "list_threads", "list_projects"}, set())
        self.assertTrue(Path(self.settings.data_dir).exists())
        found = [path for path in Path(self.settings.data_dir).rglob("*") if path.is_file()
                 and re.search(rb"chart\.py", path.read_bytes())]
        self.assertEqual(found, [], "a window title was written to disk")


if __name__ == "__main__":
    unittest.main()
