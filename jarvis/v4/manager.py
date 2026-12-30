"""The manager on Claude Code: the desk's warm session again, with one seat, no spare and its own prompt and tools.

`codex.py` has the same surface for Codex. The office decides which one runs.
"""

from jarvis.v4.brain import Brain, Result


class ClaudeManager:
    provider = "claude"

    def __init__(self, settings, *, model: str, effort: str, prompt: str, hands, cli: str, env: dict, factory=None):
        self._brain = Brain(settings, factory, prompt=prompt, model=model, effort=effort, seats=1)
        self._launch = cli, env, hands, ""
        self._recap = ""

    async def start(self) -> str | None:
        """Connect. None, or one plain sentence saying why it can't run."""
        failure = await self._brain.start(*self._launch)
        return None if failure is None else str(failure)

    def recap(self, text: str) -> None:
        """What the manager before it knew, in front of the next request."""
        self._recap = text

    async def run(self, turn, text: str) -> Result:
        result = await self._brain.run(turn, f"{self._recap}\n\n{text}" if self._recap else text)
        if result.outcome == "done":
            self._recap = ""
        return result

    async def close(self) -> None:
        await self._brain.close()
