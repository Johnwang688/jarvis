"""The connector's tools, and Jarvis's own, as a session's tools.

Only the ones an agent should have are offered, speed defaults are filled in, and every call is tagged with its task,
timed, and held at the owner's approval when the connector asks for it.
"""

import asyncio
import json
import logging
import re
from urllib.parse import urlsplit

from claude_agent_sdk._internal._mcp_compat import build_tool_server
from mcp.types import CallToolResult, Tool

from jarvis.v4.connector import ConnectorError
from jarvis.v4.pc import Pc, either, first_text, listed, which, windows

LOG = logging.getLogger("jarvis.v4")
T3_TOOLS = frozenset({"list_projects", "list_threads", "start_manager_thread", "start_thread", "message_thread",
                      "get_thread_status", "get_pending_requests", "answer_pending_request", "wait_for_threads",
                      "search_logs", "get_logs"})
# Jarvis's own tools: the first four are the desk's, the others the manager's. They never touch the PC.
OWN_TOOLS = frozenset({"hand_to_manager", "whats_running", "stop_task", "steer_task",
                       "start_job", "start_waiting_job", "jobs", "message_job", "stop_job"})
# What a model may use of the PC. A tool the connector gets later is not offered until it is added here: approving an action,
# and going on after he pressed Esc, are the owner's alone.
PC_TOOLS = frozenset({"screenshot", "get_screen_info", "list_windows", "inspect_point", "click", "move_mouse", "drag", "scroll",
                      "type_text", "press_keys", "focus_window", "run_actions", "wait"})
# After these a window may have come or gone, so the last one of a step comes back with the list of them.
CHANGES = frozenset({"click", "type_text", "press_keys", "focus_window", "run_actions", "wait"})
UNSEEN = "unseen"   # as Turn.shown: something may have changed since the model last saw the windows
CHECK_S = 3.0       # how long an answer may wait for that list
RECHECK_S = 1.5     # and for the one right before he hears how it went
# v4 waits for approvals and threads itself; the logs are for the owner's `timings`.
HIDDEN = frozenset({"await_approval", "cancel_approval", "wait_for_threads", "search_logs", "get_logs"})
BENCHMARK = ("quiz", "quizRun")
OPEN = frozenset({"pending", "approved"})
NOT_RUN = frozenset({"cancelled", "denied", "expired"})     # what cancel_approval says when the action did not run
GONE = "no such approval"       # the PC has forgotten it, so it can't be approved any more
SKIPPED = "Skipped: an earlier action in this step failed or wasn't approved. Look at what happened first."
ENDING = "This request is ending. Nothing new was sent."
LEFT = "This request is ending. The action had already been sent, so it may still run."
BUSY = "The PC is still busy with an earlier action or approval, so nothing new was sent to it."
BLOCKED = BUSY + " Tell him that, and that he can ask again in a moment. Don't try again in this request."
TAKEN = ("{id} is using the PC for this request: {ask}\nSo nothing was sent to it. If the owner is correcting or "
         "replacing {id}, pass his words on with steer_task, or stop it with stop_task and then go on. Otherwise "
         "finish without the PC, or tell him what is using it.")
WINDOWS = "The windows that are open now:\n{}"
UNCHECKED = ("The open windows couldn't be checked. Look with list_windows or a screenshot before you say whether this "
             "worked.")
DROPPED = " If he had already approved the action that was waiting, it may have partly run."
ADDED = "[{mark}] The owner added this while you were working:\n{words}"
DICTATE = Tool.model_validate({
    "name": "dictate",
    "description": "Type the owner's own dictated words into the focused app. Line breaks become spaces "
                   "unless newlines is true, which is only for when he asked for a new line or Enter.",
    "inputSchema": {"type": "object", "required": ["text"], "properties": {
        "text": {"type": "string", "minLength": 1, "maxLength": 5000},
        "newlines": {"type": "boolean", "default": False}}},
    "annotations": {"destructiveHint": True}})
_BREAKS = re.compile(r"[\r\n]+")


class Refused(Exception):
    """Jarvis won't or can't do it. The message is plain text, for a model and for the owner."""


def is_pc(name: str) -> bool:
    return name not in T3_TOOLS and name not in OWN_TOOLS


def kind_of(ran) -> str:
    """What the request turned out to be, from the tools that ran. Nothing reads his words."""
    if any(name == "dictate" for name, _ in ran):
        return "dictation"
    return "computer" if any(is_pc(name) for name, _ in ran) else "chat"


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
    approval is closed. A stop, a dead session or a cancelled call doesn't take it away. On top of that the PC belongs
    to one request, from its first PC call until it ends, so two of them never take turns on one screen.
    """

    def __init__(self):
        self.owner = None       # the turn that has the PC
        self._holder = None
        self._tasks = set()

    @property
    def holder(self) -> asyncio.Task | None:
        return None if self._holder is None or self._holder.done() else self._holder

    def claim(self, turn):
        """Take the PC for this request. Returns the request that has it instead, or None. One that was stopped gives it
        up, but the action it left behind still holds the PC until its end is known."""
        if self.owner is None or self.owner is turn or self.owner.interrupt.is_set():
            self.owner = turn
        return None if self.owner is turn else self.owner

    def release(self, turn) -> None:
        if self.owner is turn:
            self.owner = None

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
    """`only` names the connector tools to offer. `local` holds Jarvis's own: (Tool, async handler(turn, arguments)),
    whose answer is a text or a whole tool result, or Refused. They replace a connector tool of the same name."""

    def __init__(self, connector, settings, tools: list[dict], lane: Lane | None = None, pc: Pc | None = None, *, only=None,
                 local=()):
        self.connector, self.settings, self.lane, self.pc = connector, settings, lane or Lane(), pc or Pc(connector)
        self.tools, self._props = {}, {}
        self._local = {tool.name: handler for tool, handler in local}
        for raw in tools:
            name = raw["name"]
            known = name in PC_TOOLS or (name in T3_TOOLS and name not in HIDDEN)
            if known and name not in self._local and (only is None or name in only):
                clean = _without_benchmark(raw)
                self.tools[name] = Tool.model_validate(clean)
                self._props[name] = clean["inputSchema"]["properties"]
        if "type_text" in self.tools:
            self.tools["dictate"] = DICTATE
        self.has_pc = any(is_pc(name) and name != "dictate" for name in self.tools)
        self.tools.update((tool.name, tool) for tool, _ in local)
        self.names = tuple(self.tools)
        self.signature = json.dumps([tool.model_dump(mode="json", exclude_none=True) for tool in self.tools.values()],
                                    sort_keys=True)

    def server(self, session) -> dict:
        """The in-process MCP server for one session; its calls belong to whatever turn the session is running."""
        async def run(name, arguments):
            return CallToolResult.model_validate(await self.call(session.turn, name, arguments))

        return {"type": "sdk", "name": "jarvis",
                "instance": build_tool_server("jarvis", "1.0.0", list(self.tools.values()), run)}

    async def call(self, turn, name, arguments) -> dict:
        """One tool call. Words the owner added meanwhile go behind the result, marked so nothing on a screen can pass
        for them."""
        result = await self._run(turn, name, arguments)
        if turn is None or not (words := turn.take_notes()):
            return result
        added = {"type": "text", "text": ADDED.format(mark=turn.mark, words="\n".join(words))}
        return {**result, "content": [*(result.get("content") or ()), added]}

    async def _run(self, turn, name, arguments) -> dict:
        if turn is None or name not in self.tools:
            return _failed("No such tool.")
        if turn.interrupt.is_set():
            return _failed(ENDING)
        # Set by a stop, the end of this session's attempt, or Claude cancelling the call. Nothing is sent after that.
        over = asyncio.Event()
        turn.calls.append(over)
        turn.tool_start()
        try:
            async with turn.lock:     # the CLI may send a step's calls together; they run one after another
                last = turn.take_call(name)
                if turn.skip:
                    await asyncio.sleep(0.05)   # the frame that clears the flag may not have been read yet
                    if turn.skip:
                        return _failed(SKIPPED)
                pc = is_pc(name)
                if pc and not turn.blocked and (other := self.lane.claim(turn)) is not None:
                    turn.skip = True
                    return _failed(TAKEN.format(id=other.id, ask=" ".join(other.ask.split())[:120]))
                if pc and not await self._free(turn, over):
                    turn.skip = True
                    return _failed(BLOCKED)
                if over.is_set():
                    return _failed(ENDING if turn.interrupt.is_set() else SKIPPED)
                task = self.lane.follow(self._send(turn, over, name, arguments, last), pc=pc)
                turn.tasks.add(task)
                task.add_done_callback(turn.tasks.discard)
                return task.result() if await either(task, over) else _failed(LEFT)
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
                self.lane.release(turn)     # it leaves the PC alone from here on, so it isn't in anyone's way
                turn.emit("blocked", message=BUSY)
                return False
            await either(holder, over, timeout=left)
        return True

    async def _send(self, turn, over, name, arguments, last) -> dict:
        arguments = {key: value for key, value in arguments.items() if key not in BENCHMARK}
        if last and is_pc(name) and arguments.get("screenshot") is False:
            del arguments["screenshot"]     # what he is told next must come from a look, not from a guess
        target = name
        if name == "dictate":
            text = arguments["text"]
            target, arguments = "type_text", {"text": text if arguments.get("newlines") else _BREAKS.sub(" ", text).strip()}
        turn.emit("action", name=name)
        index, ok = len(turn.ran), None
        turn.ran.append((name, None))       # dispatched; the outcome is filled in when known
        if name in CHANGES:
            turn.shown = UNSEEN
        try:
            raw, ok = await (self._own(turn, name, arguments) if name in self._local
                             else self._act(turn, over, target, arguments))
        finally:
            turn.ran[index] = (name, ok)
        if name == "list_windows":
            if ok and turn.shown is not None:
                turn.shown = self._key(raw)
        elif (is_pc(name) and (last or not ok) and not self.pc.off and not over.is_set()
                and (name in CHANGES or turn.shown == UNSEEN or (name == "screenshot" and turn.shown is not None))):
            raw = await self._with_windows(turn, over, raw)
        if not ok:
            turn.skip = turn.skip or not over.is_set()      # a cancelled call that ends late has no say in the next step
        return raw

    async def _with_windows(self, turn, over, raw) -> dict:
        with turn.clock.stage("actions"):
            rows = await self.pc.fresh(over, timeout=CHECK_S, task=turn.clock.id)
        turn.shown = UNSEEN if rows is None else which(rows)      # a list that came too late is asked for once more
        said = UNCHECKED if rows is None else WINDOWS.format(listed(rows))
        return {**raw, "content": [*(raw.get("content") or ()), {"type": "text", "text": said}]}

    @staticmethod
    def _key(raw):
        try:
            return which(windows(raw))
        except Exception:       # a list nobody can read shows nothing
            return UNSEEN

    async def changed(self, turn) -> str:
        """The open windows, when they are no longer the ones the model saw after its last action. Otherwise ""."""
        if turn.shown is None or self.pc.off:
            return ""
        seen, turn.shown = turn.shown, None
        with turn.clock.stage("actions"):
            rows = await self.pc.fresh(turn.interrupt, timeout=RECHECK_S, task=turn.clock.id)
        if rows is None or turn.interrupt.is_set() or (now := which(rows)) == seen:
            return ""
        turn.shown = now
        return listed(rows)

    async def _own(self, turn, name, arguments) -> tuple[dict, bool | None]:
        """One of Jarvis's own tools, with the same answer as `_act`."""
        try:
            with turn.clock.stage("actions"):
                raw = await self._local[name](turn, arguments)
        except Refused as error:
            return _failed(str(error)), False
        except Exception as error:      # its text could hold what was said
            LOG.warning("tool %s broke: %s", name, type(error).__name__)
            return _failed("That broke inside Jarvis, and it may have been done. Check before you try it again."), None
        if isinstance(raw, str):
            raw = {"content": [{"type": "text", "text": raw}]}
        return raw, not raw.get("isError")

    async def _act(self, turn, over, target, arguments) -> tuple[dict, bool | None]:
        """The result and whether it worked: True, False, or None when it may have run."""
        try:
            sent = self.pc.clock()
            with turn.clock.action():
                if target == "list_windows":
                    async with asyncio.timeout(self.settings.call_timeout):
                        raw = await self.pc.ask(over, task=turn.clock.id)
                else:
                    raw = await self.connector.call(target, self._speedy(target, arguments), task=turn.clock.id,
                                                    timeout=self.settings.call_timeout, over=over)
            if is_pc(target):
                raw = self.pc.heard(raw, None if target == "get_screen_info" else sent)    # a pause doesn't refuse that one
            held = fields(raw)
            if held.get("status") == "needs_approval" and isinstance(held.get("approvalId"), str):
                return await self._hold(turn, over, held)
        except TimeoutError:
            return _failed("The PC didn't list its windows in time. Nothing was changed."), False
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
        approval_id, final, errors = held["approvalId"], None, 0
        withdrawn = turn.held[approval_id] = asyncio.Event()
        turn.emit("approval", id=approval_id, link=link if web(link) else None, summary=str(held.get("summary") or ""),
                  expiresAt=held.get("expiresAt"))
        with turn.clock.stage("approval"):
            while final is None and errors < 2 and not (over.is_set() or withdrawn.is_set()):   # one failed poll is ok
                try:
                    answer = await self._poll(turn, approval_id, over, withdrawn)
                except ConnectorError:
                    answer = {"isError": True}
                if answer is None:      # he withdrew it, the request or its session ended, or Claude cancelled the call
                    break
                if told := self._stopped(answer):
                    del turn.held[approval_id]
                    return self._dropped(turn, approval_id, told)
                status = fields(answer).get("status")
                if answer.get("isError") or not isinstance(status, str):
                    errors += 1
                elif status not in OPEN:
                    final = answer
        del turn.held[approval_id]
        if final is not None:
            status = fields(final).get("status")
            turn.emit("approval_settled", id=approval_id, status=status)
            return final, status == "executed"
        # No final status: the approval is ours until it is closed, or nobody can free the PC. Its answer says what happened.
        closed, answer = await self._cancel(turn.clock.id, approval_id)
        if not closed:      # the PC stays taken until it is, and this answer doesn't wait for that
            self.lane.follow(self._close(turn.clock.id, approval_id), pc=True)
        if told := self._stopped(answer):
            return self._dropped(turn, approval_id, told)
        status = fields(answer).get("status") if closed else None
        if status == "executed":
            turn.emit("approval_settled", id=approval_id, status=status)
            return answer, True
        if status in NOT_RUN:
            turn.emit("approval_settled", id=approval_id, status=status)
            return _failed("The approval was withdrawn. Nothing was done."), False
        turn.emit("approval_settled", id=approval_id, status="unknown")
        return _failed("The approval ended without an answer, so the action may have run. "
                       "Look at the screen before doing it again."), None

    def _stopped(self, answer) -> str:
        """What to tell the model when an approval's answer is that PC control was stopped. Otherwise ""."""
        told = self.pc.heard(answer)
        return "" if told is answer else first_text(told)

    @staticmethod
    def _dropped(turn, approval_id, told) -> tuple[dict, None]:
        """The stop closed every approval, so there is nothing left to wait for or to withdraw."""
        turn.emit("approval_settled", id=approval_id, status="unknown")
        return _failed(told + DROPPED), None

    async def _poll(self, turn, approval_id, *ends) -> dict | None:
        """One await_approval, or None when one of `ends` is set first."""
        poll = self.settings.approval_poll_s
        call = asyncio.ensure_future(self.connector.call(
            "await_approval", {"approvalId": approval_id, "timeoutSeconds": poll}, task=turn.clock.id, timeout=poll + 30))
        try:
            return call.result() if await either(call, *ends) else None
        finally:
            call.cancel()
            await asyncio.gather(call, return_exceptions=True)

    async def _cancel(self, task_id, approval_id) -> tuple[bool, dict]:
        """One cancel_approval: whether the approval is closed now, and the answer."""
        try:
            answer = await self.connector.call("cancel_approval", {"approvalId": approval_id}, task=task_id, timeout=5.0)
        except ConnectorError:
            return False, {}
        if not isinstance(answer, dict):
            return False, {}
        if answer.get("isError"):
            return GONE in first_text(answer) or bool(self._stopped(answer)), answer
        status = fields(answer).get("status")
        return isinstance(status, str) and status not in OPEN, answer     # "approved" means it is running right now

    async def _close(self, task_id, approval_id) -> None:
        """Ask until the approval is closed, or so late that the PC has let it expire by itself."""
        clock = asyncio.get_running_loop().time
        until = clock() + self.settings.approval_limit_s
        while clock() < until and not (await self._cancel(task_id, approval_id))[0]:
            await asyncio.sleep(self.settings.approval_retry_s)


def _without_benchmark(raw: dict) -> dict:
    """The quiz fields are for the owner's timed runs; the model never sees them."""
    schema = dict(raw["inputSchema"])
    schema["properties"] = {key: value for key, value in schema.get("properties", {}).items() if key not in BENCHMARK}
    if "required" in schema:
        schema["required"] = [key for key in schema["required"] if key not in BENCHMARK]
    return {**raw, "inputSchema": schema}
