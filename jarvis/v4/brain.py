"""One warm Claude session and a connected spare.

The CLI process stays up between requests, so a request pays for the model and nothing else. A failed or
overlong session is swapped for the spare, which is told what was said. Nothing here reads the owner's words
to decide anything: one model with tools chooses what to do.
"""

import asyncio
from collections import deque
from contextlib import aclosing
from dataclasses import dataclass
import os
from pathlib import Path
import tempfile

from jarvis.v3 import claude_jobs
from jarvis.v3.voice.claude_brain import _login_error, _voice_client
from jarvis.v4.hands import T3_TOOLS

PREFIX = "mcp__jarvis__"
HERE = Path(__file__).parent
MESSAGES = {
    "cli_missing": "The Claude command isn't installed. Install Claude Code and sign in.",
    "cli_version": "The Claude command is too old. Update Claude Code.",
    "connect_timeout": "Claude took too long to start.",
    "connect_failed": "Claude wouldn't start.",
    "not_signed_in": "Claude is signed out. Run `claude` once and sign in, then try again.",
    "usage_limit": "The Claude plan limit is reached. Try again after it resets.",
    "process_failed": "Claude stopped working twice. Try again.",
    "step_limit": "That took more steps than I allow myself, so I stopped.",
    "time_limit": "That took too long, so I stopped.",
    "stopped": "Stopped.",
}
LOOSE = "The last action ({}) had already been sent, so it may still go through. Check before you ask for it again."
UNSETTLED = "An earlier action may still be finishing, so look at the screen first."
DISCONNECT_S = 15.0     # the SDK's own disconnect ends with terminate and reap: let it finish
_NOTE = ("The connector's own notes follow. Jarvis v4 already handles approvals and waiting for threads by "
         "itself: never call await_approval or wait_for_threads, and ignore what the notes say about them.")


class BrainError(Exception):
    """`code` is a key of MESSAGES."""

    def __init__(self, code: str):
        super().__init__(MESSAGES[code])
        self.code = code


class _Failure(Exception):
    """The session can't be trusted any more. `reason` is a key of MESSAGES."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass
class Result:
    outcome: str          # done, failed, stopped or timeout
    text: str = ""
    reason: str = ""
    loose: str = ""       # the action that had been sent and whose end isn't known

    @property
    def message(self) -> str:
        said = MESSAGES.get(self.reason, "")
        return f"{said} {LOOSE.format(self.loose)}" if self.loose else said


def preflight(settings) -> tuple[str, dict]:
    """The CLI to run and the environment to give it, or BrainError when it can't run."""
    cli = claude_jobs.resolve_native_cli()
    if cli is None:
        raise BrainError("cli_missing")
    environ = os.environ.copy()
    env = claude_jobs._job_env("v4", False, {}, environ=environ)
    version = claude_jobs.cli_version_status(cli, cwd=settings.data_dir, env=env)
    if version != "ok":
        raise BrainError({"too_old": "cli_version", "timeout": "connect_timeout"}.get(version, "connect_failed"))
    # The SDK adds this to the daemon's environment instead of replacing it, so blank what the job env dropped.
    return cli, {**dict.fromkeys(environ.keys() - env.keys(), ""), **env}


def _why(text, status=None) -> str:
    low = (text or "").lower()
    if status == 401 or _login_error(text):
        return "not_signed_in"
    if status == 429 or "usage limit" in low or "limit reached" in low:
        return "usage_limit"
    return "process_failed"


class Turn:
    """One request, or one thread report, as the session and the hands both see it."""

    def __init__(self, clock, emit, settings, *, report: bool = False):
        self.clock, self.emit, self.settings, self.report = clock, emit, settings, report
        self.interrupt = asyncio.Event()    # set by a stop, a limit or the end of the service
        self.calls = []                     # each tool call's own "over": nothing is sent once it is set
        self.tasks = set()                  # calls that were let go and are not finished
        self.waited = set()                 # those that already had their action_settle_s
        self.blocked = False                # an earlier action kept the PC: this request leaves the PC alone
        self.reason = None                  # why: stopped, step_limit or time_limit
        self.drain_until = None
        self.lock = asyncio.Lock()          # one tool call at a time, in the order they arrived
        self.skip = False                   # a call in this step failed: the rest are skipped
        self.busy = 0                       # tool calls running: the model isn't expected to speak
        self.ran, self.threads = [], []     # (tool, ok: True, False or None when unknown) and the threads started
        self.sent = False                   # the current session took the request
        self.quiet = None                   # the silence timeout while a session is being read
        self.session = None
        self.steps = 0
        self.step_start = self.step_began = clock.clock()   # of the next step; of the step being streamed
        self.said = False                   # some text already went out in this request
        self.text = []                      # this step's text
        self.step_in = self.step_cached = self.step_out = 0

    @property
    def loose(self) -> str:
        """The last action, when it was sent and its end isn't known: still running, or its answer was lost."""
        pc = [row for row in self.ran if row[0] not in T3_TOOLS]     # a thread call says nothing about the PC
        return next((rows[-1][0] for rows in (pc, self.ran) if rows and rows[-1][1] is None), "")

    def end(self, reason: str) -> None:
        if self.reason is None:
            self.reason = reason
            self.drain_until = asyncio.get_running_loop().time() + self.settings.interrupt_timeout
            self.interrupt.set()
            self.recall()
            self.arm()

    def recall(self, since=None) -> None:
        """Nothing more leaves for the calls made so far, or for one and those behind it. What has left is followed to
        its end, and approvals are withdrawn."""
        for over in self.calls[self.calls.index(since) if since else 0:]:
            over.set()

    def tool_start(self) -> None:
        self.busy += 1
        self.arm()

    def tool_end(self) -> None:
        self.busy -= 1
        self.step_start = self.clock.clock()    # the next model step starts when this result goes back
        self.arm()

    def arm(self) -> None:
        """Move the silence deadline: none while a tool runs, a fixed one while an interrupt lands."""
        if self.quiet is None or self.quiet.expired():
            return
        if self.interrupt.is_set():
            self.quiet.reschedule(self.drain_until)
        elif self.busy:
            self.quiet.reschedule(None)
        else:
            self.quiet.reschedule(asyncio.get_running_loop().time() + self.settings.output_timeout)


class _Session:
    def __init__(self):
        self.client = self.directory = self.turn = None
        self.fresh = False        # new or replaced and not yet used: it gets the recap
        self.spare = False        # promoted from the spare and not yet used: its request is labelled "spare"
        self.broken = False
        self.context = 0


class Brain:
    def __init__(self, settings, client_factory=None):
        self.s = settings
        self.factory = client_factory or _voice_client
        self.hands = self.instructions = self.cli = self.env = None
        self.active = None
        self.spare = None           # a task that makes a _Session
        self.history = deque(maxlen=settings.recap_turns)
        self.turns = 0
        self._retiring = set()
        self.unsettled = False      # an action was still running when its turn was given up on

    async def start(self, cli, env, hands, instructions) -> BrainError | None:
        """Connect the first session. A failure is returned, not raised: the next request tries again."""
        self.cli, self.env, self.hands, self.instructions = cli, env, hands, instructions
        failure = None
        try:
            self.active = await self._connect()
        except BrainError as error:
            failure = error
        self.top_up()
        return failure

    async def replace(self, hands, instructions) -> None:
        """New tools mean new sessions; the recap carries over. The old ones are handed over before any wait."""
        self.hands, self.instructions = hands, instructions
        old, self.active = self.active, None
        spare, self.spare = self.spare, None
        if old is not None:
            self._retire(old)
        if spare is not None:
            if not spare.done():
                spare.cancel()      # its own connect cleans up after it
            elif not spare.cancelled() and spare.exception() is None:
                self._retire(spare.result())
        try:
            self.active = await self._connect()
            self.active.fresh = True
        except BrainError:
            pass
        self.top_up()

    def top_up(self) -> None:
        """Keep a spare connecting or connected."""
        if self.spare is None or (self.spare.done() and (self.spare.cancelled() or self.spare.exception())):
            self.spare = asyncio.create_task(self._connect())
            self.spare.add_done_callback(lambda task: task.cancelled() or task.exception())

    def states(self) -> tuple[str, str]:
        """The active session and the spare: ready, connecting or down."""
        spare = self.spare
        if spare is None or (spare.done() and (spare.cancelled() or spare.exception())):
            spare_state = "down"
        else:
            spare_state = "ready" if spare.done() else "connecting"
        return ("ready" if self.active else "connecting" if spare_state != "down" else "down"), spare_state

    @property
    def context(self) -> int:
        return self.active.context if self.active else 0

    def remember(self, request: str, reply: str) -> None:
        self.history.append((request, reply))

    async def run(self, turn: Turn, text: str) -> Result:
        loop = asyncio.get_running_loop()
        left = max(0.0, self.s.task_timeout - (turn.clock.clock() - turn.clock.started))
        limit = loop.call_later(left, turn.end, "time_limit")
        try:
            result = await self._run(turn, text)
        finally:
            limit.cancel()
        if result.outcome == "done" and not turn.report:
            self.turns += 1
            self.remember(text, result.text)
        return result

    async def _run(self, turn, text) -> Result:
        try:
            result = await self._go(turn, text)
        finally:
            await self._settle(turn)
        if result.outcome != "done" and turn.loose:
            result.loose, self.unsettled = turn.loose, True
        return result

    async def _go(self, turn, text) -> Result:
        if turn.interrupt.is_set():
            return self._ended(turn)
        try:
            session = await self._acquire(turn)
        except BrainError as error:
            return self._unavailable(turn, error)
        if session is None:
            return self._ended(turn)
        if not turn.report:
            turn.emit("started", id=turn.clock.id, session=turn.clock.session)
        failed = free = 0
        while not turn.interrupt.is_set():
            turn.sent = False
            try:
                reply = await self._attempt(session, turn, text)
            except _Failure as failure:
                await self._settle(turn)
                if failure.reason != "usage_limit":     # the limit isn't the session's fault
                    self._drop(session)
                if failure.reason in ("not_signed_in", "usage_limit"):
                    return Result("failed", reason=failure.reason)
                if turn.sent or free == 2:
                    if failed:
                        return Result("failed", reason="process_failed")
                    failed = 1
                else:
                    free += 1       # it was dead before it took the request: that is not a try
                if turn.said:
                    turn.emit("restart")    # what was streamed so far is not the answer
                    turn.said = False
                turn.text.clear()
                try:
                    session = await self._acquire(turn)
                except BrainError as error:
                    return self._unavailable(turn, error)
                if session is None:
                    break
                continue
            if reply is None:       # interrupted
                if session.broken:
                    self._drop(session)
                break
            self._rotate(session)
            return Result("done", reply)
        return self._ended(turn)

    async def _settle(self, turn) -> None:
        """Wait once for the actions that left, up to action_settle_s. One that takes longer goes on and keeps the PC."""
        waits = turn.tasks - turn.waited
        turn.waited |= waits
        if waits and (await asyncio.wait(waits, timeout=self.s.action_settle_s))[1]:
            self.unsettled = self.unsettled or any(ok is None for _, ok in turn.ran)

    def _unavailable(self, turn, error) -> Result:
        """No session could be had; a stop that came first is what the owner asked for, not a failure."""
        return self._ended(turn) if turn.interrupt.is_set() else Result("failed", reason=error.code)

    @staticmethod
    def _ended(turn) -> Result:
        if turn.reason == "stopped":
            return Result("stopped", reason="stopped")
        return Result("timeout", reason=turn.reason)

    async def _acquire(self, turn) -> _Session | None:
        """The session to use, with the request's label set: warm, spare or cold. None when the turn ended first."""
        self.top_up()
        if self.active is None:
            task = self.spare
            turn.clock.session = "spare" if task.done() else "cold"
            if not task.done():
                ended = asyncio.ensure_future(turn.interrupt.wait())
                try:
                    await asyncio.wait({task, ended}, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    ended.cancel()
                if not task.done():     # stopped: the connect gets the drain time a running turn gets, then stays the spare
                    await asyncio.wait({task}, timeout=max(0.0, turn.drain_until - asyncio.get_running_loop().time()))
                    if not task.done():
                        return None
            self.spare = None
            self.active = await task
            self.active.fresh = self.active.spare = True
            self.top_up()
        else:
            turn.clock.session = "spare" if self.active.spare else "warm"
        return self.active

    def _rotate(self, session) -> None:
        """A long conversation costs more per step: hand over to the spare if it's ready."""
        spare = self.spare
        if (session.context >= self.s.rotate_tokens and spare is not None and spare.done()
                and not spare.cancelled() and spare.exception() is None):
            self.active, self.spare = spare.result(), None
            self.active.fresh = self.active.spare = True
            self._retire(session)
            self.top_up()

    async def _attempt(self, session, turn, text) -> str | None:
        """One go at the request on one session: the reply, None when interrupted, or _Failure."""
        from claude_agent_sdk import AssistantMessage, ResultMessage, StreamEvent

        client, session.turn, turn.session = session.client, turn, session
        message = self._message(session, turn, text)
        interrupter = asyncio.create_task(self._interrupt_when_asked(client, turn))
        try:
            async with asyncio.timeout(None) as quiet:
                turn.quiet = quiet
                turn.arm()
                turn.step_start = turn.clock.clock()
                await client.query(message)
                turn.sent = True
                async with aclosing(client.receive_response()) as stream:
                    async for item in stream:
                        if isinstance(item, StreamEvent):
                            if item.parent_tool_use_id is None:
                                self._frame(session, turn, item.event)
                        elif isinstance(item, AssistantMessage):
                            if item.error and not turn.interrupt.is_set():
                                raise _Failure(_why(str(item.error)))
                        elif isinstance(item, ResultMessage):
                            if turn.interrupt.is_set():
                                return None
                            if item.is_error or item.subtype != "success":
                                raise _Failure(_why(" ".join([item.result or "", *(item.errors or ())]),
                                                    item.api_error_status))
                            return item.result or "".join(turn.text)
            raise _Failure("process_failed")     # the stream ended without a result
        except TimeoutError:
            if turn.interrupt.is_set():          # the interrupt didn't land in time
                session.broken = True
                return None
            raise _Failure("process_failed") from None
        except _Failure:
            raise
        except Exception as error:
            raise _Failure(_why(str(error))) from None
        finally:
            turn.quiet = session.turn = None
            turn.recall()       # before any wait: a call that is still queued must not slip out
            interrupter.cancel()
            await asyncio.gather(interrupter, return_exceptions=True)

    @staticmethod
    async def _interrupt_when_asked(client, turn) -> None:
        await turn.interrupt.wait()
        try:
            await client.interrupt()
        except Exception:
            pass      # the drain deadline replaces a session that won't answer

    def _message(self, session, turn, text) -> str:
        """The request, with a recap in front when the session has taken over from another."""
        note = f"{UNSETTLED}\n\n" if self.unsettled else ""
        self.unsettled = False
        if not session.fresh:
            return note + text
        session.fresh = session.spare = False
        n, parts = self.s.recap_chars, []
        if self.history:
            parts.append("This is a new session, so here is what was said before.\n" + "\n".join(
                f"Owner: {ask[:n]}\nJarvis: {answer[:n]}" for ask, answer in self.history))
        if turn.ran:
            parts.append("In the request below you already used: " + ", ".join(
                f"{name} ({'ok' if ok else 'failed' if ok is False else 'may have run'})" for name, ok in turn.ran)
                + ". Look at the screen before you continue, and don't repeat finished work.")
        if not parts:
            return note + text
        return note + "\n\n".join([*parts, ("Your next job:\n" if turn.report else "The owner now says:\n") + text])

    def _frame(self, session, turn, event) -> None:
        if turn.interrupt.is_set():
            return
        kind, clock = event.get("type"), turn.clock
        if kind == "message_start":
            turn.skip = False
            turn.steps += 1
            if turn.steps > self.s.max_steps:
                turn.end("step_limit")
                return
            usage = event.get("message", {}).get("usage") or {}
            turn.step_in = (usage.get("input_tokens") or 0) + (usage.get("cache_creation_input_tokens") or 0)
            turn.step_cached = usage.get("cache_read_input_tokens") or 0
            turn.step_out = 0
            turn.step_began = turn.step_start     # a tool result may move step_start before this step ends
            turn.text.clear()
            clock.mark_first("model")
        elif kind == "content_block_start":
            clock.mark_first("model")
        elif kind == "content_block_delta" and event.get("delta", {}).get("type") == "text_delta":
            words = event["delta"]["text"]
            if words and not turn.text and turn.said:
                turn.emit("text", text="\n")     # one step's words must not run into the last step's
            turn.text.append(words)
            turn.said = turn.said or bool(words)
            turn.emit("text", text=words)
        elif kind == "message_delta":
            turn.step_out = (event.get("usage") or {}).get("output_tokens") or 0
        elif kind == "message_stop":
            clock.model_step(turn.step_began)
            clock.count_tokens(input=turn.step_in, cached=turn.step_cached, output=turn.step_out)
            session.context = turn.step_in + turn.step_cached
        turn.arm()

    async def _connect(self) -> _Session:
        from claude_agent_sdk import ClaudeAgentOptions

        session = _Session()
        ok = False
        try:
            session.directory = tempfile.TemporaryDirectory(prefix="session-", dir=self.s.data_dir)
            names = self.hands.names
            options = ClaudeAgentOptions(
                model=self.s.model, effort=self.s.effort, system_prompt=self._system_prompt(), tools=[],
                mcp_servers={"jarvis": self.hands.server(session)}, strict_mcp_config=True,
                allowed_tools=[PREFIX + name for name in names], permission_mode="dontAsk", setting_sources=[],
                include_partial_messages=True, extra_args=claude_jobs.SESSION_FLAGS.copy(),
                cwd=session.directory.name, cli_path=self.cli, stderr=lambda _: None,
                env={**self.env, "ENABLE_TOOL_SEARCH": "false", **self.s.extra_env})
            session.client = self.factory(options)
            async with asyncio.timeout(self.s.connect_timeout):
                await session.client.connect()
            ok = True
            return session
        except TimeoutError:
            raise BrainError("connect_timeout") from None
        except Exception as error:
            raise BrainError("not_signed_in" if _login_error(str(error)) else "connect_failed") from None
        finally:
            if not ok:
                self._retire(session)

    def _system_prompt(self) -> str:
        parts = [(HERE / "prompt.md").read_text(), *(path.read_text() for path in sorted((HERE / "skills").glob("*.md")))]
        if self.instructions:
            parts.append(f"{_NOTE}\n\n{self.instructions}")
        return "\n\n".join(part.strip() for part in parts)

    async def _discard(self, session) -> None:
        if session.client is not None:
            try:
                async with asyncio.timeout(DISCONNECT_S):
                    await session.client.disconnect()
            except Exception:
                pass
        if session.directory is not None:
            session.directory.cleanup()

    def _drop(self, session) -> None:
        """A dead session goes in the background: the request doesn't wait for its process to be reaped."""
        if self.active is session:
            self.active = None
        self._retire(session)

    def _retire(self, session) -> None:
        task = asyncio.create_task(self._discard(session))
        self._retiring.add(task)
        task.add_done_callback(self._retiring.discard)

    async def close(self) -> None:
        spare, self.spare = self.spare, None
        if spare is not None:
            spare.cancel()
            await asyncio.gather(spare, return_exceptions=True)
            if not spare.cancelled() and spare.exception() is None:
                await self._discard(spare.result())
        active, self.active = self.active, None
        if active is not None:
            await self._discard(active)
        await asyncio.gather(*self._retiring, return_exceptions=True)
