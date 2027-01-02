"""Jarvis's voice: `mode.VoiceMode` runs `live` (GPT-Live, over the network) or `local` (on this PC).

Nothing here runs, listens or connects until the owner turns voice on.
"""

import asyncio
import logging

SEVERAL = "More than one request is running, so this stopped none of them. Ask him which one he means."
LOG = logging.getLogger(__name__)


class Why(str):
    """A whole explanation for the terminal and the page, and a `short` one for the pop-up, which has two lines."""

    def __new__(cls, text: str, short: str):
        why = super().__new__(cls, text)
        why.short = short
        return why

    def __reduce__(self):
        return str, (str(self),)        # a copy is plain text


TURNED_OFF = "Voice was turned off again before it had started."


def spawn(jobs: set, work) -> asyncio.Task:
    """Run this next to everything else. `jobs` holds it until it ends, and a failure is logged without its words."""
    def ended(job):
        jobs.discard(job)
        if not job.cancelled() and job.exception() is not None:
            LOG.warning("v4 voice: a step failed, %s", type(job.exception()).__name__)

    job = asyncio.ensure_future(work)
    jobs.add(job)
    job.add_done_callback(ended)
    return job
