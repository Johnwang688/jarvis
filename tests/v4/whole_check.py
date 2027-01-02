"""One conversation through the whole of v4: speech, the desk, the manager, T3 threads and the spoken report.

Only the ends are made up: GPT-Live, Claude, the connector with the PC and T3 behind it, and the pop-up. All on loopback.
"""

import asyncio
from dataclasses import replace
import unittest

from fake_claude import FakeClaude, say, use
from fake_connector import text
from fake_live import KEY, FakeLive
from jarvis.v4.prefs import write_key
from jarvis.v4.service import Service
from jarvis.v4.voice.mode import VoiceMode
from service_check import CLICK, USAGE
from voice2_core_check import JOB, LINK, Case, news
from voice2_live_check import Link

OTHER = {**JOB, "title": "Docs page", "brief": "Write the docs page."}


class Conversation(Case):
    async def talk(self, desk, manager):
        live = FakeLive().__enter__()
        self.addCleanup(live.__exit__)
        self.live, self.links, self.front = live, [], ("Code", "chart.py - fixture")
        self.fake.replies["list_windows"] = lambda _args: text([{"app": self.front[0], "title": self.front[1], "front": True}])
        self.settings = replace(self.settings, live_url=live.url, openai_key_file=self.base / "live.key")

        def voice(service):
            def link(session_factory):
                self.links.append(Link(session_factory))
                return self.links[-1]

            return VoiceMode(service, link_factory=link)

        self.claude, self.manager = FakeClaude(*desk), FakeClaude(*manager)
        self.service = Service(self.settings, client_factory=self.claude, manager_factory=self.manager, usage=lambda: USAGE,
                               preflight=lambda: ("/nonexistent/claude", {"PATH": "/nonexistent"}), voice_factory=voice)
        await self.service.start()
        self.addAsyncCleanup(self.service.close)
        self.hub = self.service.hub
        await self.warm()
        await asyncio.sleep(0.2)
        self.assertEqual((live.peers, self.fake.named("list_windows")), ([], []))      # all of it is off so far
        self.assertTrue((await self.do("settings", cloudAllowed=True))["ok"])
        write_key(self.settings, KEY)
        self.service.awareness.every_s = 0.05
        self.service.awareness.min_gap_s = 0
        answer = await self.do("voice", on=True, engine="cloud")
        self.assertTrue(answer["ok"], answer)
        await self.until(lambda: self.hub.get("voice")["state"] == "ready", "voice")
        self.assertEqual(live.peers, [])            # and GPT-Live costs nothing until he holds the key
        self.links[-1].session.key(True)
        await self.until(lambda: self.service.voice._engine._up(), "the connection")
        self.links[-1].session.key(False)
        self.peer, self.said = live.peer, 0

    async def ask(self, words):
        """He says it, GPT-Live delegates it, and the desk gets it."""
        self.said += 1
        self.peer.heard(words, start=self.said * 10_000)
        self.peer.delegate(f"item_{self.said}", offset=self.said * 10_000 + 1000)
        await self.until(lambda: any(words in query for query in self.claude.queries), f"{words!r} at the desk")

    async def told(self, words, ident=None):
        """GPT-Live is given these words to say: the answer to one delegation, or news of its own."""
        return await self.until(lambda: next((row for row in self.peer.of("session.commentary.append")
                                              if words in row["content"] and row["delegation_id"] == ident), None),
                                f"{words!r} to be told")

    async def hears(self, report):
        """Jarvis tells this report by himself: GPT-Live gets it, says it, and the pop-up plays all of it."""
        await self.told(report)
        link = self.links[-1]
        count = len(link.audio)
        self.peer.says(report, start=self.said * 10_000 + 5000)
        await self.until(lambda: any(row[4] for row in link.audio[count:]), "the end of the speech")
        link.session.played(link.audio[-1][0])
        await self.seen("reports", lambda row: row["text"] == report and row["heard"], "a heard report")

    def query(self, words):
        return next(query for query in self.claude.queries if words in query)

    async def test_he_delegates_works_on_and_hears_back(self):
        await self.talk(
            desk=[[use(("hand_to_manager", {"request": "Fix the labels and write the docs page."})), say("On it.")],
                  [use(("click", CLICK)), say("Zoomed in.")],
                  [use(("stop_task", {"id": "J2"})), say("I asked the docs thread to stop.")],
                  [use(("steer_task", {"id": "J1", "text": "Keep the old font."})), say("Passed on.")]],
            manager=[[use(("start_job", JOB), ("start_job", OTHER)), say("Both threads started.")],
                     [say("The labels thread asks which font to use.")], [say("The labels are fixed.")]])

        # Delegate by voice. The desk knows which window he means, and the manager starts the threads.
        await self.until(lambda: self.hub.get("desktop").get("title") == "chart.py - fixture", "the front window")
        await self.ask("Have threads fix these labels and write the docs.")
        self.assertIn("chart.py", self.query("fix these labels"))
        await self.told("On it.", "item_1")
        await self.seen("jobs", lambda row: row["id"] == "J2" and row["state"] == "running", "both jobs")
        self.assertIn("Fix the labels and write the docs page.", self.manager.queries[0])
        self.assertEqual([call["arguments"]["project"] for call in self.fake.named("start_thread")], ["fixture", "fixture"])
        await self.hears("Both threads started.")

        # Another manager takes over. The jobs stay, and nothing starts twice.
        self.assertTrue((await self.do("manager", provider="claude", model="claude-sonnet-5-6", effort="medium"))["ok"])
        await self.until(lambda: (self.hub.get("manager")["model"], self.hub.get("manager")["state"])
                         == ("claude-sonnet-5-6", "ready"), "the other manager")

        # He switches windows in silence and uses the PC while the threads run.
        self.front = ("chrome", "Totals report")
        await self.until(lambda: self.hub.get("desktop").get("title") == "Totals report", "the new front window")
        await self.ask("Zoom in here.")
        await self.told("Zoomed in.", "item_2")
        query = self.query("Zoom in here.")
        self.assertIn("Totals report", query)
        self.assertNotIn("chart.py", query)
        self.assertIn("fix these labels", query)            # what was said before goes with it
        self.assertEqual(len(self.fake.named("click")), 1)
        self.assertEqual([row["state"] for row in self.hub.get("jobs")], ["running", "running"])

        # He stops one of them. The other goes on, asks, is answered and reports.
        await self.ask("Stop the docs one.")
        await self.told("I asked the docs thread to stop.", "item_3")
        self.assertEqual([call["arguments"]["threadId"] for call in self.fake.named("message_thread")], ["thread-2"])
        self.assertTrue(self.row("jobs", "J2")["stopAsked"])
        self.assertFalse(self.row("jobs", "J1").get("stopAsked"))
        self.feed(news(reason="needs-you", status="waiting", message="Which font?", at=1,
                       pendingQuestions=[{"question": "Which font?"}]))
        await self.hears("The labels thread asks which font to use.")
        await self.ask("Tell it to keep the old font.")
        await self.told("Passed on.", "item_4")
        self.assertEqual(self.fake.named("message_thread")[-1]["arguments"]["threadId"], "thread-1")
        self.feed(news(at=30))
        await self.hears("The labels are fixed.")
        self.assertEqual((self.row("jobs", "J1")["state"], self.row("jobs", "J1")["link"]), ("finished", LINK + "thread-1"))

        self.assertEqual(len(self.fake.named("start_thread")), 2)
        self.assertEqual(self.fake.named("screenshot"), [])
        self.assertTrue((await self.do("voice", on=False))["ok"])
        self.assertEqual((self.hub.get("desktop"), self.hub.get("voice")["on"]), ({"watching": False}, False))
        self.assertEqual(len(self.live.peers), 1)


if __name__ == "__main__":
    unittest.main()
