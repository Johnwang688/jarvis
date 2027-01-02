"""The desk: every request comes here first. Two run at once, a third waits its turn, and each is stopped on its own.

Everything that changes a request runs on one loop, and decides and writes without waiting in between: `submit`, `stop`,
`steer`, `withdraw`, the start of the next request and the end of one. So a stop meets a request that is waiting,
running or over, never something in between, and words that are added either reach the model or are refused.
"""

import asyncio
from collections import deque
import logging
import time

from jarvis.v4.brain import Result, Turn, answer
from jarvis.v4.hands import Refused, kind_of
from jarvis.v4.records import TaskClock

LOG = logging.getLogger("jarvis.v4")
SEATS = 2
ROWS = 30
TEXT_CHARS = 200
CONTEXT = "What was going on when he asked. This is information, not a request:"
BUSY_STATES = ("waiting", "working", "approval")
STEPS = {name: step for step, names in {
    "Looking at the screen": "screenshot get_screen_info inspect_point", "Looking at the windows": "list_windows",
    "Switching windows": "focus_window", "Clicking": "click", "Moving the mouse": "move_mouse", "Dragging": "drag",
    "Scrolling": "scroll", "Typing": "type_text dictate", "Pressing keys": "press_keys",
    "Using the PC": "run_actions", "Waiting for the screen": "wait", "Handing it to the manager": "hand_to_manager",
    "Checking what is running": "whats_running", "Stopping a task": "stop_task",
    "Passing on a correction": "steer_task",
    "Looking at the projects": "list_projects", "Looking at the threads": "list_threads",
    "Reading a thread": "get_thread_status", "Reading a question": "get_pending_requests",
    "Answering a question": "answer_pending_request", "Writing to a thread": "message_thread",
    "Starting a job": "start_job start_waiting_job", "Checking the jobs": "jobs", "Writing to a job": "message_job",
    "Stopping a job": "stop_job"
}.items() for name in names.split()}


class Board:
    """The Hub's `tasks` and `approvals`, for the desk and the manager alike."""

    def __init__(self, hub, *, clock=time.time):
        self.hub, self.clock = hub, clock
        self._rows, self._approvals = {}, {}

    def put(self, id: str, **fields) -> None:
        row = self._rows.setdefault(id, {"id": id, "kind": "desk", "text": "", "state": "waiting", "step": "",
                                         "at": self.clock()})
        row.update(fields)
        row["text"] = row["text"][:TEXT_CHARS]
        over = [key for key, row in self._rows.items() if row["state"] not in BUSY_STATES]
        for old in over[:max(0, len(self._rows) - ROWS)]:
            del self._rows[old]
        self.hub.set("tasks", list(self._rows.values()))

    def event(self, id: str, event: str, fields: dict, *, running: bool) -> None:
        """What a request's session or hands report. One that is over still has its approvals to settle."""
        if event == "approval":
            self._approvals[fields["id"]] = {"id": fields["id"], "task": id, "summary": fields["summary"],
                                             "link": fields["link"], "expiresAt": fields["expiresAt"]}
        elif event == "approval_settled":
            self._approvals.pop(fields["id"], None)
        self.hub.set("approvals", list(self._approvals.values()))
        change = {"action": {"state": "working", "step": STEPS.get(fields.get("name"), "Working")},
                  "approval": {"state": "approval", "step": "Waiting for your approval"},
                  "approval_settled": {"state": "working", "step": ""},
                  "blocked": {"step": "The PC is still busy"}}.get(event)
        if running and change:
            self.put(id, **change)

    def end(self, id: str, result) -> None:
        state = {"done": "done", "stopped": "stopped"}.get(result.outcome, "failed")
        self.put(id, state=state, step="" if state == "done" else result.message or result.text)


class Task:
    def __init__(self, id: str, text: str, via: str, turn, context: str, emit):
        self.id, self.text, self.via, self.turn, self.context, self.emit = id, text, via, turn, context, emit
        self.done = asyncio.get_running_loop().create_future()      # -> brain.Result, never an exception
        self.cloud = False              # asked of GPT-Live, which may open a connection to answer
        self.hands = []                 # what it handed over: office.Hand
        self.feed = asyncio.Queue()     # what comes of those: (event, fields), and None as each one ends


class Desk:
    def __init__(self, settings, hub, board: Board, brain, lane, *, record):
        self.s, self.hub, self.board, self.brain, self.lane, self.record = settings, hub, board, brain, lane, record
        self.running, self.queue = [], deque()
        self.closed = False
        self._count = 0
        self._serving = set()

    def submit(self, text: str, *, via: str = "typed", context: str = "", emit=None) -> Task:
        if self.closed:
            raise Refused("Jarvis is stopping.")
        self._count += 1
        id = f"T{self._count}"
        clock = TaskClock(model=self.s.model, input="voice" if via == "voice" else "typed")
        turn = Turn(clock, lambda event, **fields: self._event(task, event, fields), self.s, id=id, ask=text)
        task = Task(id, text, via, turn, context, emit)
        if via != "voice":      # the voice writes down what it hears and says by itself
            self.hub.line("you", text, via=via)
        self.board.put(id, text=text)
        self.queue.append(task)
        self._next()
        return task

    def busy(self) -> list[Task]:
        return [*self.running, *self.queue]

    async def stop(self, id: str | None = None) -> list[str]:
        """Stop one request, by its id or its record's, or all of them. Waits, not for ever, until they have ended."""
        tasks = [task for task in self.busy() if id in (None, task.id, task.turn.clock.id)]
        for task in [task for task in tasks if task in self.queue]:     # first, or the end of another would start it
            self.queue.remove(task)
            task.turn.end("stopped")
            self._end(task, Result("stopped", reason="stopped"))
        for task in tasks:
            task.turn.end("stopped")
        left = [task.done for task in tasks if not task.done.done()]
        if left:
            await asyncio.wait(left, timeout=self.s.interrupt_timeout + self.s.action_settle_s + 2)
        return [task.id for task in tasks]

    def steer(self, id: str, text: str) -> bool:
        """Add words to a request that is waiting or running. False when there is none, or its answer is final."""
        task = next((task for task in self.busy() if task.id == id), None)
        return task is not None and task.turn.note(text)

    def withdraw(self, approval: str) -> bool:
        """Take back one held action. Its request goes on and hears about it."""
        event = next((task.turn.held[approval] for task in self.running if approval in task.turn.held), None)
        if event is not None:
            event.set()
        return event is not None

    async def close(self) -> None:
        self.closed = True
        await self.stop()

    def _next(self) -> None:
        while self.queue and len(self.running) < SEATS and not self.closed:
            task = self.queue.popleft()
            self.running.append(task)
            self.board.put(task.id, state="working")
            serving = asyncio.create_task(self._serve(task))
            self._serving.add(serving)
            serving.add_done_callback(self._serving.discard)

    async def _serve(self, task) -> None:
        turn, result = task.turn, Result("stopped", reason="stopped")
        turn.began = turn.clock.clock()
        asked = f"{task.text}\n\n{CONTEXT}\n{task.context}" if task.context else task.text
        try:
            result = await answer(self.brain.run, turn, asked)
        except Exception as error:
            LOG.warning("request failed: %s", type(error).__name__)
            result = Result("failed", reason="process_failed")
        finally:
            self.running.remove(task)
            self.lane.release(turn)
            self._end(task, result)
            self._next()

    def _end(self, task, result) -> None:
        turn, kind = task.turn, kind_of(task.turn.ran)
        self.record(turn.clock.finish(kind=kind, outcome=result.outcome))
        self.board.end(task.id, result)
        said = result.text if result.outcome == "done" else result.message
        if task.via != "voice" and said:
            self.hub.line("jarvis", said, via=task.via)
        LOG.info("request outcome=%s kind=%s steps=%d actions=%d", result.outcome, kind, turn.steps, turn.clock.actions)
        if not task.done.done():
            task.done.set_result(result)

    def _event(self, task, event: str, fields: dict):
        self.board.event(task.id, event, fields, running=task in self.running)
        return task.emit(event, **fields) if task.emit is not None else None
