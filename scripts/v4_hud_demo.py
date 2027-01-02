#!/usr/bin/env python3
"""The v4 HUD with a made-up Jarvis behind it: the real state and server, a fake command, no models and no network.

    python scripts/v4_hud_demo.py [--port N] [--quiet] [--boot]

Type to get an answer. A message with "build", "fix" or "review" in it becomes a job that runs, asks a question and
finishes once answered. The first made-up job does the same by itself. --boot prints the address and nothing else.
"""

import argparse
import asyncio
from itertools import count
from pathlib import Path
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from jarvis.v4.prefs import MANAGERS  # noqa: E402
from jarvis.v4.settings import Settings  # noqa: E402
from jarvis.v4.state import Hub  # noqa: E402
from jarvis.v4.web import Web  # noqa: E402

ENDED = ("done", "failed", "stopped", "finished")


class Demo:
    """A stand-in for the service. Everything here runs on the loop, so nothing overlaps."""

    def __init__(self, settings, *, quiet=False, pace=1.0):
        self.s, self.hub, self.pace = settings, Hub(), pace
        self._ids = count(10)
        self.hub.set("manager", {"provider": "claude", "model": "claude-opus-5-6", "effort": "high", "state": "ready",
                                 "note": "", "choices": MANAGERS})
        self.hub.set("settings", {"cloudAllowed": False, "keySet": True, "voiceId": "", "voiceDescription": "",
                                  "usdLimit": 1.0, "idleSeconds": 30, "localReady": True})
        self.hub.update("voice", usdLimit=1.0)
        if not quiet:
            self._seed()

    def _seed(self):
        now = time.time()
        self.hub.line("you", "How is the chart fix going?", via="typed")
        self.hub.line("jarvis", "It is still running. I will tell you when it needs something.")
        self.hub.set("tasks", [self._task("T1", "desk", "Open the example notes", "done")])
        self.hub.set("jobs", [
            self._job("J1", "Fix the chart labels", "running", last="Reading the plotting code."),
            self._job("J2", "Review the chart fix", "waiting", after="J1"),
            self._job("J3", "Add a theme switch to the settings page", "needs-you",
                      question="Should the switch follow the system setting when nothing was chosen?"),
            self._job("J4", "Update the example README", "finished", last="The new section is in a branch."),
        ])
        self.hub.set("approvals", [{"id": "A1", "task": "T1", "link": "https://example.invalid/approve",
                                    "summary": "Send the drafted message to user@example.com",
                                    "expiresAt": now + 290}])
        self.hub.set("reports", [{"id": "R1", "job": "J4", "kind": "finished", "heard": False, "at": now - 120,
                                  "text": "The README update finished. Nothing was merged."}])

    def start(self):
        if self._find("jobs", "J1"):
            self._later(20, self._ask, "J1")

    async def command(self, op, **fields):
        handler = getattr(self, "_op_" + op, None)
        if handler is None:
            return {"ok": False, "message": "The demo doesn't do that."}
        return handler(**fields)

    # ---- commands ----

    def _op_voice(self, on, engine=None):
        if on:
            self.hub.update("voice", on=True, engine=engine or "local", state="starting")
            self._later(0.8, self._ready)
            return {"ok": True, "message": "Voice is starting."}
        self.hub.update("voice", on=False, engine=None, state="off", micMuted=False, speakerMuted=False)
        self.hub.set("desktop", {"watching": False})
        return {"ok": True, "message": "Voice is off."}

    def _op_mute(self, mic=None, speaker=None):
        if mic is not None:
            self.hub.update("voice", micMuted=mic)
        if speaker is not None:
            self.hub.update("voice", speakerMuted=speaker)
        muted = mic if mic is not None else speaker
        return {"ok": True, "message": f"{'Mic' if mic is not None else 'Speaker'} {'muted' if muted else 'on'}."}

    def _op_hush(self):
        speaking = self.hub.get("voice")["state"] == "speaking"
        if speaking:
            self.hub.update("voice", state="ready")
        return {"ok": True, "message": "Stopped talking." if speaking else "Jarvis wasn't talking."}

    def _op_say(self, text):
        self.hub.line("you", text, via="typed")
        ident = f"T{next(self._ids)}"
        self.hub.set("tasks", self.hub.get("tasks")[-20:] + [self._task(ident, "desk", text[:200], "working")])
        self._later(1.0, self._answer, ident, text)
        return {"ok": True, "message": f"Sent as {ident}.", "id": ident}

    def _op_stop(self, id=None):
        if id and id.startswith("J"):
            job = self._find("jobs", id)
            if not job or job["state"] in ENDED:
                return {"ok": False, "message": "That job isn't running."}
            self._change("jobs", id, stopAsked=True)
            self._later(3, self._stopped, id)
            return {"ok": True, "message": "Stop asked. It shows here until the thread ends."}
        hit = [t["id"] for t in self.hub.get("tasks") if t["state"] not in ENDED and id in (None, t["id"])]
        for ident in hit:
            self._change("tasks", ident, state="stopped")
        return {"ok": bool(hit), "message": "Stopped." if hit else "Nothing to stop."}

    def _op_steer(self, id, text):
        section = "jobs" if id.startswith("J") else "tasks"
        row = self._find(section, id)
        if not row or row["state"] in ENDED:
            return {"ok": False, "message": "That has already ended."}
        if section == "jobs" and row["state"] == "needs-you":
            self._change("jobs", id, state="running", question="", last="Got your answer.")
            self._later(8, self._finish, id)
        elif section == "jobs":
            self._change("jobs", id, last="Read your note.")
        else:
            self._change("tasks", id, step="Read your note")
        return {"ok": True, "message": "Passed on."}

    def _op_read(self, id):
        self._change("reports", id, heard=True)
        return {"ok": True, "message": "Marked as read."}

    def _op_withdraw(self, id):
        rows = self.hub.get("approvals")
        self.hub.set("approvals", [a for a in rows if a["id"] != id])
        return {"ok": True, "message": "Withdrawn. Nothing was sent."}

    def _op_open(self, id):
        return {"ok": True, "message": f"Demo: the PC would open the page for {id}."}

    def _op_manager(self, provider, model, effort):
        self.hub.update("manager", provider=provider, model=model, effort=effort, state="starting")
        self._later(1.5, self.hub.update, "manager", state="ready")
        return {"ok": True, "message": "Switching the manager."}

    def _op_settings(self, **fields):
        limit = fields.get("usdLimit", 0)
        if not 0 <= limit <= 50:
            return {"ok": False, "message": "The daily limit must be from 0 to 50 dollars."}
        self.hub.update("settings", **fields)
        if "usdLimit" in fields:
            self.hub.update("voice", usdLimit=limit)
        return {"ok": True, "message": "Saved."}

    # ---- what happens later ----

    def _ready(self):
        if self.hub.get("voice")["state"] == "starting":
            self.hub.update("voice", state="ready")
            self.hub.set("desktop", {"watching": True, "app": "Code", "title": "chart.py - fixture-app",
                                     "project": "fixture-app", "at": time.time()})

    def _answer(self, ident, text):
        task = self._find("tasks", ident)
        if not task or task["state"] != "working":
            return
        work = any(word in text.lower() for word in ("build", "fix", "review"))
        reply = "I've handed that to the manager." if work else "Here is a made-up answer from the demo."
        if work:
            job = f"J{next(self._ids)}"
            self.hub.set("jobs", self.hub.get("jobs") + [self._job(job, text[:80], "running", last="Starting work.")])
            self._later(6, self._ask, job)
        voice = self.hub.get("voice")
        aloud = voice["state"] == "ready" and not voice["speakerMuted"]
        line = self.hub.line("jarvis", reply.split()[0], final=False, via="voice" if aloud else "typed")
        self._later(0.8, self._speak, ident, line, reply, aloud)

    def _speak(self, ident, line, reply, aloud):
        self.hub.line("jarvis", reply, id=line, via="voice" if aloud else "typed")
        if self._find("tasks", ident) and self._find("tasks", ident)["state"] == "working":
            self._change("tasks", ident, state="done")
        if aloud and self.hub.get("voice")["state"] == "ready":
            self.hub.update("voice", state="speaking")
            self._later(4, self._quiet)

    def _quiet(self):
        if self.hub.get("voice")["state"] == "speaking":
            self.hub.update("voice", state="ready")

    def _ask(self, ident):
        job = self._find("jobs", ident)
        if job and job["state"] == "running" and not job["stopAsked"]:
            self._change("jobs", ident, state="needs-you", question="Keep the current font, or use the system one?")

    def _finish(self, ident):
        job = self._find("jobs", ident)
        if not job or job["state"] != "running" or job["stopAsked"]:
            return
        self._change("jobs", ident, state="finished", last="Done. The change is in a branch.")
        report = {"id": f"R{next(self._ids)}", "job": ident, "kind": "finished", "heard": False, "at": time.time(),
                  "text": f"“{job['title']}” finished. Nothing was merged."}
        self.hub.set("reports", self.hub.get("reports") + [report])
        for other in self.hub.get("jobs"):
            if other["state"] == "waiting" and other["after"] == ident:
                self._change("jobs", other["id"], state="running", last="Checking the change.")
                self._later(8, self._ask, other["id"])

    def _stopped(self, ident):
        job = self._find("jobs", ident)
        if job and job["stopAsked"]:
            self._change("jobs", ident, state="stopped", question="", stopAsked=False)

    # ---- helpers ----

    def _later(self, seconds, what, *args, **kwargs):
        asyncio.get_running_loop().call_later(seconds * self.pace, lambda: what(*args, **kwargs))

    def _find(self, section, ident):
        return next((row for row in self.hub.get(section) if row["id"] == ident), None)

    def _change(self, section, ident, **fields):
        self.hub.set(section, [{**row, **fields} if row["id"] == ident else row for row in self.hub.get(section)])

    @staticmethod
    def _task(ident, kind, text, state):
        return {"id": ident, "kind": kind, "text": text, "state": state, "step": "", "at": time.time()}

    @staticmethod
    def _job(ident, title, state, *, after=None, last="", question=""):
        return {"id": ident, "title": title, "project": "fixture-app", "state": state, "after": after, "last": last,
                "link": "https://example.invalid/thread", "question": question, "stopAsked": False, "at": time.time()}


async def serve(args):
    with tempfile.TemporaryDirectory(prefix="v4-hud-demo-") as folder:
        demo = Demo(Settings(Path(folder), Path(folder) / "link", hud_port=args.port), quiet=args.quiet)
        web = Web(demo)
        if not await web.start():
            raise SystemExit("That port is taken.")
        demo.start()
        print(web.url if args.boot else f"The HUD demo is at {web.url}\nCtrl-C stops it.", flush=True)
        try:
            await asyncio.Event().wait()
        finally:
            await web.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=0, help="0 picks a free one")
    parser.add_argument("--quiet", action="store_true", help="start with nothing going on")
    parser.add_argument("--boot", action="store_true", help="print only the address")
    try:
        asyncio.run(serve(parser.parse_args()))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
