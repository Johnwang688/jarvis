"""What Jarvis knows about the PC itself: whether the owner has turned PC control off, and which windows are open.

Every look at the windows goes through here, so there is never a second one on its way: on an overloaded PC they would
pile up behind each other. Titles are written by whatever is on screen, so they are cleaned and only ever information.
"""

import asyncio
import json
import re
import time
import unicodedata

from jarvis.v4.connector import ConnectorError

ANSWER_S = 120.0        # longer than the connector's own limits: until then the PC may still be working on the last look
TITLE_CHARS = 120
APP_CHARS = 60
MOST = 30
ENDING = "This request is ending."
_OFF = re.compile(r"(?P<esc>John stopped computer use\b)|(?P<lost>Computer use is stopped\b)"
                  r"|(?P<pause>Paused: (?!.*\bhas since resumed\b)|Stopped: John pushed the mouse\b)", re.DOTALL)
_WHY = {"esc": "He stopped PC control by pressing Esc.",
        "lost": "PC control stopped by itself: what watches for his Esc key quit, so a press may have been missed.",
        "pause": "He paused PC control."}
_PARTLY = "may already have happened"
_BATCH = re.compile(r"Batch: \d+ of \d+ steps ran; [^.]*\.")
WAY_BACK = ("Only he can turn it back on, with Resume Claude on the approvals page. Nothing he says or writes to you "
            "does it.")
REFUSED = ("{why} {done}Everything that was waiting was dropped. Tell him that it is off and how it comes back. " + WAY_BACK
           + " End your turn, and don't try again in this request.")
STILL_OFF = ("{why} That was still so when Jarvis last looked, but he may turn it back on at any moment. So if this needs "
             "the PC, try it before you say it is off. If he only asks whether it is on, look with list_windows and do nothing "
             "else. " + WAY_BACK)
BACK_ON = ("PC control is back on: he resumed it. Whatever was said before about it being off is over, so use the PC as "
           "usual. What he had asked for before the stop ended with it: do that only if he asks for it again.")


class Pc:
    """`off` is why PC control is off, or "". `lifts` counts how often it came back."""

    def __init__(self, connector, *, clock=time.monotonic):
        self.connector, self.clock = connector, clock
        self.off, self.lifts = "", 0
        self._off_at = 0.0
        self._look: asyncio.Task | None = None

    def heard(self, raw, sent: float | None = None) -> dict:
        """Take in the answer to a call that left at `sent`, or without it when the PC answers that call while it is off
        too. A refusal comes back in Jarvis's own words: the connector's suggest a way back that doesn't exist here."""
        said = first_text(raw)
        refusal = _OFF.match(said) if raw.get("isError") else None
        if refusal is not None:
            self.off, self._off_at = _WHY[refusal.lastgroup], self.clock()
            done = "Some of this call's input may already have happened; nothing was undone. " if _PARTLY in said else ""
            if (batch := _BATCH.search(said)) is not None:
                done += batch[0] + " "
            return {"content": [{"type": "text", "text": REFUSED.format(why=self.off, done=done)}], "isError": True}
        # An answer from before the stop proves nothing.
        if self.off and not raw.get("isError") and sent is not None and sent > self._off_at:
            self.off = ""
            self.lifts += 1
        return raw

    def look(self, task: str | None = None) -> asyncio.Task:
        """The list of windows: the one that is on its way, or a new one. Whoever waits must not cancel it."""
        if self._look is None:
            self._look = asyncio.create_task(self._read(task))
            self._look.add_done_callback(self._seen)
        return self._look

    async def fresh(self, *ends, timeout: float | None = None, task: str | None = None) -> list[dict] | None:
        """The windows as they are after this moment, or None when that can't be had in time."""
        try:
            async with asyncio.timeout(timeout):
                return windows(await self.ask(*ends, task=task))
        except Exception:       # whatever went wrong, nothing was seen
            return None

    async def ask(self, *ends, task: str | None = None) -> dict:
        """The connector's answer to a list asked for now. Raises when one of `ends` comes first."""
        # One that is on its way may show the time before, and only when it is over may the next one go. All who waited for
        # it share that next one.
        if self._look is not None and not await either(self._look, *ends):
            raise ConnectorError("ended", ENDING, ran=False)
        look = self.look(task)
        if not await either(look, *ends):
            raise ConnectorError("ended", ENDING)
        return look.result()

    async def check(self, *ends, timeout: float) -> None:
        """Before a request, when PC control was off: has he turned it back on?"""
        if self.off:
            await self.fresh(*ends, timeout=timeout)

    def note(self, lifts: int) -> str:
        """What a session that last heard of `lifts` lifts must know before its next request."""
        if self.off:
            return STILL_OFF.format(why=self.off)
        return BACK_ON if self.lifts > lifts else ""

    async def close(self) -> None:
        if self._look is not None:
            self._look.cancel()
            await asyncio.gather(self._look, return_exceptions=True)

    async def _read(self, task) -> dict:
        sent = self.clock()
        return self.heard(await self.connector.call("list_windows", {}, task=task, timeout=ANSWER_S), sent)

    def _seen(self, look) -> None:
        self._look = None       # nothing of an old list is kept
        look.cancelled() or look.exception()


def first_text(raw: dict) -> str:
    """"" for anything that isn't a tool result with a text in it: no answer may raise while an approval is open."""
    blocks = raw.get("content") if isinstance(raw, dict) else None
    return next((block["text"] for block in (blocks if isinstance(blocks, list) else ())
                 if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)), "")


def windows(raw: dict) -> list[dict]:
    """The rows of a window list, with clean names. Raises when it isn't one."""
    if raw.get("isError"):
        raise ValueError("the window list failed")
    return [{"app": clean(row.get("app"), APP_CHARS), "title": clean(row.get("title"), TITLE_CHARS),
             "front": row.get("front") is True and not row.get("minimized"), "minimized": bool(row.get("minimized")),
             "hwnd": str(row.get("hwnd"))}
            for row in json.loads(first_text(raw))]


def which(rows: list[dict]) -> tuple:
    """What must differ for the windows to have changed: which there are, and the one in front with the letters of its
    title. Other titles and every counter, clock and spinner change all the time and say nothing about a request."""
    front = next((row for row in rows if row["front"]), None)
    return (frozenset((row["app"], row["hwnd"]) for row in rows),
            front and (front["hwnd"], "".join(char for char in front["title"] if char.isalpha())))


def listed(rows: list[dict]) -> str:
    """The windows as text for a model, the one in front first."""
    lines = []
    for row in sorted(rows, key=lambda row: (not row["front"], row["minimized"]))[:MOST]:
        title = row["title"].replace('"', "'")      # so a title cannot close its own quotes
        state = " (in front)" if row["front"] else " (minimized)" if row["minimized"] else ""
        lines.append(f'- {row["app"] or "unknown app"}, "{title}"{state}')
    return "\n".join(lines) or "- none"


def clean(value, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    # Every "C" category: control, format (direction overrides, zero width), surrogates and private use.
    kept = "".join(" " if char.isspace() else char for char in value
                   if char.isspace() or not unicodedata.category(char).startswith("C"))
    return " ".join(kept.split())[:limit]


async def either(task, *ends, timeout=None) -> bool:
    """Wait for `task` or one of the events, whichever is first: whether the task is done. It isn't cancelled here."""
    ended = [asyncio.ensure_future(event.wait()) for event in ends]
    try:
        await asyncio.wait({task, *ended}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        return task.done()
    finally:
        for waiter in ended:
            waiter.cancel()
