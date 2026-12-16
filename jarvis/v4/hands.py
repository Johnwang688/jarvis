"""The connector's tools as the session's tools.

Hidden ones are left out, speed defaults are filled in, and every call is tagged with its task, timed,
and held at the owner's approval when the connector asks for it.
"""

import asyncio
from datetime import datetime, timezone
import json
import re
from urllib.parse import urlsplit

from claude_agent_sdk._internal._mcp_compat import build_tool_server
from mcp.types import CallToolResult, Tool

from jarvis.v4.connector import ConnectorError

T3_TOOLS = frozenset({"list_projects", "list_threads", "start_manager_thread", "start_thread", "message_thread",
                      "get_thread_status", "get_pending_requests", "answer_pending_request", "wait_for_threads",
                      "search_logs", "get_logs"})
# v4 waits for approvals and threads itself; the logs are for the owner's `timings`.
HIDDEN = frozenset({"await_approval", "cancel_approval", "wait_for_threads", "search_logs", "get_logs"})
THREAD_TOOLS = ("start_thread", "start_manager_thread")
BENCHMARK = ("quiz", "quizRun")
OPEN = frozenset({"pending", "approved"})
NOT_RUN = frozenset({"cancelled", "denied", "expired"})     # what cancel_approval says when the action did not run
GONE = "no such approval"       # the PC has forgotten it, so it can't be approved any more
SKIPPED = "Skipped: an earlier action in this step failed or wasn't approved. Look at the screen first."
ENDING = "This request is ending. Nothing new was sent."
LEFT = "This request is ending. The action had already been sent, so it may still run."
BUSY = "The PC is still busy with an earlier action or approval, so nothing new was sent to it."
BLOCKED = BUSY + " Tell him that, and that he can ask again in a moment. Don't try again in this request."
REPORTING = "No tools while you report on a thread. Say it in one or two sentences."
DICTATE = Tool.model_validate({
    "name": "dictate",
    "description": "Type the owner's own dictated words into the focused app. Line breaks become spaces "
                   "unless newlines is true, which is only for when he asked for a new line or Enter.",
    "inputSchema": {"type": "object", "required": ["text"], "properties": {
        "text": {"type": "string", "minLength": 1, "maxLength": 5000},
        "newlines": {"type": "boolean", "default": False}}},
    "annotations": {"destructiveHint": True}})
_BREAKS = re.compile(r"[\r\n]+")


def kind_of(ran) -> str:
    """What the request turned out to be, from the tools that ran. Nothing reads his words."""
    if any(name in THREAD_TOOLS and ok for name, ok in ran):
        return "thread"
    if any(name == "dictate" for name, _ in ran):
        return "dictation"
    return "computer" if any(name not in T3_TOOLS for name, _ in ran) else "chat"


def first_text(raw: dict) -> str:
    """"" for anything that isn't a tool result with a text in it: no answer may raise while an approval is open."""
    blocks = raw.get("content") if isinstance(raw, dict) else None
    return next((block["text"] for block in (blocks if isinstance(blocks, list) else ())
                 if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)), "")


def fields(raw: dict) -> dict:
    try:
        data = json.loads(first_text(raw))
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _failed(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": True}


def web(link) -> bool:
    return (isinstance(link, str) and link.isprintable() and " " not in link
            and urlsplit(link).scheme in ("http", "https"))


class Lane:
    """The PC, for one action at a time across every request and session.

    The action holds it, not whoever is waiting for the answer: from before it is sent until its answer is in or its
    approval is closed. A stop, a dead session or a cancelled call doesn't take it away.
    """

    def __init__(self):
        self._holder = None
        self._tasks = set()

    @property
    def holder(self) -> asyncio.Task | None:
        return None if self._holder is None or self._holder.done() else self._holder

    def follow(self, work, *, pc: bool) -> asyncio.Task:
        """Run `work` to its end whoever leaves. With `pc` it holds the PC, or takes it over from the action it closes."""
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(lambda done: (self._tasks.discard(done), done.cancelled() or done.exception()))
        if pc:
            self._holder = task
        return task

    async def close(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)


class Hands:
    def __init__(self, connector, settings, tools: list[dict], lane: Lane | None = None):
        self.connector, self.settings, self.lane = connector, settings, lane or Lane()
        self.tools, self._props = {}, {}
        for raw in tools:
            if raw["name"] not in HIDDEN:
                clean = _without_benchmark(raw)
                self.tools[raw["name"]] = Tool.model_validate(clean)
                self._props[raw["name"]] = clean["inputSchema"]["properties"]
        if "type_text" in self.tools:
            self.tools["dictate"] = DICTATE
        self.names = tuple(self.tools)
        self.has_pc = any(name not in T3_TOOLS and name != "dictate" for name in self.names)
        self.signature = json.dumps([tool.model_dump(mode="json", exclude_none=True) for tool in self.tools.values()],
                                    sort_keys=True)

    def server(self, session) -> dict:
        """The in-process MCP server for one session; its calls belong to whatever turn the session is running."""
        async def run(name, arguments):
            return CallToolResult.model_validate(await self._run(session.turn, name, arguments))

        return {"type": "sdk", "name": "jarvis",
                "instance": build_tool_server("jarvis", "1.0.0", list(self.tools.values()), run)}

    async def _run(self, turn, name, arguments) -> dict:
        if turn is None or name not in self.tools:
            return _failed("No such tool.")
        if turn.report:
            return _failed(REPORTING)
        if turn.interrupt.is_set():
            return _failed(ENDING)
        # Set by a stop, the end of this session's attempt, or Claude cancelling the call. Nothing is sent after that.
        over = asyncio.Event()
        turn.calls.append(over)
        turn.tool_start()
        try:
            async with turn.lock:     # the CLI may send a step's calls together; they run one after another
                if turn.skip:
                    await asyncio.sleep(0.05)   # the frame that clears the flag may not have been read yet
                    if turn.skip:
                        return _failed(SKIPPED)
                pc = name not in T3_TOOLS
                if pc and not await self._free(turn, over):
                    turn.skip = True
                    return _failed(BLOCKED)
                if over.is_set():
                    return _failed(ENDING if turn.interrupt.is_set() else SKIPPED)
                task = self.lane.follow(self._send(turn, over, name, arguments), pc=pc)
                turn.tasks.add(task)
                task.add_done_callback(turn.tasks.discard)
                return task.result() if await _either(task, over) else _failed(LEFT)
        except asyncio.CancelledError:      # what waits behind a cancelled call was planned on top of it
            turn.recall(since=over)
            raise
        finally:
            turn.calls.remove(over)
            turn.tool_end()

    async def _free(self, turn, over) -> bool:
        """Wait for the PC, but not for ever. False when it is still taken: then this request leaves the PC alone."""
        if turn.blocked:
            return False
        until = asyncio.get_running_loop().time() + self.settings.pc_wait_s
        while (holder := self.lane.holder) is not None and not over.is_set():
            left = until - asyncio.get_running_loop().time()
            if left <= 0:
                turn.blocked = True
                turn.emit("blocked", message=BUSY)
                return False
            await _either(holder, over, timeout=left)
        return True

    async def _send(self, turn, over, name, arguments) -> dict:
        arguments = {key: value for key, value in arguments.items() if key not in BENCHMARK}
        target = name
        if name == "dictate":
            text = arguments["text"]
            target, arguments = "type_text", {"text": text if arguments.get("newlines") else _BREAKS.sub(" ", text).strip()}
        turn.emit("action", name=name)
        index, before, ok = len(turn.ran), _now(), None
        turn.ran.append((name, None))       # dispatched; the outcome is filled in when known
        try:
            raw, ok = await self._act(turn, over, target, arguments)
        finally:
            turn.ran[index] = (name, ok)
        if not ok:
            turn.skip = turn.skip or not over.is_set()      # a cancelled call that ends late has no say in the next step
        elif name in THREAD_TOOLS:
            self._started(turn, arguments, raw, before)
        return raw

    async def _act(self, turn, over, target, arguments) -> tuple[dict, bool | None]:
        """The result and whether it worked: True, False, or None when it may have run."""
        try:
            with turn.clock.action():
                raw = await self.connector.call(target, self._speedy(target, arguments), task=turn.clock.id,
                                                timeout=self.settings.call_timeout, over=over)
            held = fields(raw)
            if held.get("status") == "needs_approval" and isinstance(held.get("approvalId"), str):
                return await self._hold(turn, over, held)
        except ConnectorError as error:
            if error.ran is False:
                return _failed(f"{error} It didn't run."), False
            return _failed(f"{error} It may have run; look before doing it again."), None
        return raw, not raw.get("isError")

    def _speedy(self, name, arguments) -> dict:
        """The owner waits on every picture, so ask for the quick kind unless the model chose."""
        props = self._props[name]
        shot = name == "screenshot" or (
            "screenshot" in props and arguments.get("screenshot", props["screenshot"].get("default", True)) is not False)
        if not shot:
            return arguments
        arguments = dict(arguments)
        if "settleMs" in props:
            arguments.setdefault("settleMs", self.settings.settle_ms)
        if "fastShot" in props and not (name == "screenshot" and arguments.get("region")):
            arguments.setdefault("fastShot", True)
        return arguments

    async def _hold(self, turn, over, held) -> tuple[dict, bool | None]:
        """Wait here for the owner so the model doesn't spend steps polling. Returns the final answer."""
        link = held.get("approveAt")
        turn.emit("approval", link=link if web(link) else None, summary=str(held.get("summary") or ""),
                  expiresAt=held.get("expiresAt"))
        approval_id, final, errors = held["approvalId"], None, 0
        with turn.clock.stage("approval"):
            while final is None and errors < 2 and not over.is_set():     # one failed poll is retried
                try:
                    answer = await self._poll(turn, over, approval_id)
                except ConnectorError:
                    answer = {"isError": True}
                if answer is None:      # the request or its session ended, or Claude cancelled the call
                    break
                status = fields(answer).get("status")
                if answer.get("isError") or not isinstance(status, str):
                    errors += 1
                elif status not in OPEN:
                    final = answer
        if final is not None:
            status = fields(final).get("status")
            turn.emit("approval_settled", status=status)
            return final, status == "executed"
        # No final status: the approval is ours until it is closed, or nobody can free the PC. Its answer says what happened.
        closed, answer = await self._cancel(turn.clock.id, approval_id)
        if not closed:      # the PC stays taken until it is, and this answer doesn't wait for that
            self.lane.follow(self._close(turn.clock.id, approval_id), pc=True)
        status = fields(answer).get("status") if closed else None
        if status == "executed":
            turn.emit("approval_settled", status=status)
            return answer, True
        if status in NOT_RUN:
            turn.emit("approval_settled", status=status)
            return _failed("The approval was withdrawn. Nothing was done."), False
        turn.emit("approval_settled", status="unknown")
        return _failed("The approval ended without an answer, so the action may have run. "
                       "Look at the screen before doing it again."), None

    async def _poll(self, turn, over, approval_id) -> dict | None:
        """One await_approval, or None when the call is over first."""
        poll = self.settings.approval_poll_s
        call = asyncio.ensure_future(self.connector.call(
            "await_approval", {"approvalId": approval_id, "timeoutSeconds": poll}, task=turn.clock.id, timeout=poll + 30))
        try:
            return call.result() if await _either(call, over) else None
        finally:
            call.cancel()
            await asyncio.gather(call, return_exceptions=True)

    async def _cancel(self, task_id, approval_id) -> tuple[bool, dict]:
        """One cancel_approval: whether the approval is closed now, and the answer."""
        try:
            answer = await self.connector.call("cancel_approval", {"approvalId": approval_id}, task=task_id, timeout=5.0)
        except ConnectorError:
            return False, {}
        if not isinstance(answer, dict) or answer.get("isError"):
            return GONE in first_text(answer), answer
        status = fields(answer).get("status")
        return isinstance(status, str) and status not in OPEN, answer     # "approved" means it is running right now

    async def _close(self, task_id, approval_id) -> None:
        """Ask until the approval is closed, or so late that the PC has let it expire by itself."""
        clock = asyncio.get_running_loop().time
        until = clock() + self.settings.approval_limit_s
        while clock() < until and not (await self._cancel(task_id, approval_id))[0]:
            await asyncio.sleep(self.settings.approval_retry_s)

    @staticmethod
    def _started(turn, arguments, raw, before) -> None:
        thread = fields(raw).get("threadId")
        if isinstance(thread, str):
            link = fields(raw).get("link")
            turn.threads.append({"id": thread, "title": str(arguments.get("title") or ""),
                                 "link": link if web(link) else None, "at": before})   # the watch starts before the call


async def _either(task, over, timeout=None) -> bool:
    """Wait for `task` or the end of the call, whichever is first: whether the task is done. It is never cancelled here."""
    ended = asyncio.ensure_future(over.wait())
    try:
        await asyncio.wait({task, ended}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        return task.done()
    finally:
        ended.cancel()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _without_benchmark(raw: dict) -> dict:
    """The quiz fields are for the owner's timed runs; the model never sees them."""
    schema = dict(raw["inputSchema"])
    schema["properties"] = {key: value for key, value in schema.get("properties", {}).items() if key not in BENCHMARK}
    if "required" in schema:
        schema["required"] = [key for key in schema["required"] if key not in BENCHMARK]
    return {**raw, "inputSchema": schema}
