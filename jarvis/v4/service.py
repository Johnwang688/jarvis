"""The background process: a socket, the desk, the manager's office and the connector's tools.

Every request leaves one timing record, kept on disk until the connector takes it. Logs hold codes and counts, never
what was said, typed or read. The voice and the HUD are parts that may be missing: Jarvis runs on without them.

`command` is the one way in for the HUD, the pop-up and the voice. It has no command that approves anything.
"""

import asyncio
import fcntl
from importlib.util import find_spec
import json
import logging
import os
import signal
import socket
import struct
import sys

from jarvis.v4 import opening, records
from jarvis.v4.brain import Brain, BrainError, Result, preflight
from jarvis.v4.connector import Connector, ConnectorError
from jarvis.v4.desk import BUSY_STATES, Board, Desk
from jarvis.v4.hands import T3_TOOLS, Hands, Lane, Refused, first_text, web
from jarvis.v4.office import Office, string, tool, words
from jarvis.v4.outbox import Outbox
from jarvis.v4.pc import Pc
from jarvis.v4.prefs import ENGINES, MANAGERS, Prefs, read_key
from jarvis.v4.state import Hub
from jarvis.v4.voice import TURNED_OFF

LOG = logging.getLogger("jarvis.v4")
FIELDS = {"id", "startedAt", "kind", "input", "model", "session", "outcome", *records._TIMES, *records._COUNTS}
VOICE_SETTINGS = ("voiceEngine", "cloudAllowed", "voice", "voiceId", "voiceDescription", "usdLimit", "idleSeconds",
                  "maxMinutes", "openMic", "talkKey")
TEXT_LIMIT = 20_000         # of one request or correction
ID = string("Its id, such as T4, M2 or J1.", 40)
HAND_OVER = tool(
    "hand_to_manager",
    "Hand coding, research or other long work to the manager, and anything about a job or a T3 thread. It works by "
    "itself and its answer reaches the owner by itself.",
    "request",
    request=string("Everything the manager needs, because it hears nothing else: his exact constraints in his own "
                   "words, the project, and what words like \"it\" stand for.", TEXT_LIMIT))
RUNNING = tool("whats_running", "What is going on now: requests, jobs, held approvals and reports he hasn't heard.",
               read_only=True)
STOP_TASK = tool("stop_task", "Stop one request (T or M) or one job (J). Nothing else is stopped.", "id", id=ID)
STEER_TASK = tool("steer_task", "Pass the owner's correction on to a request (T or M) or a job (J) that is running.",
                  "id", "text", id=ID, text=string("His words, and what they refer to.", TEXT_LIMIT))


class ServiceError(Exception):
    """The message is plain text for the owner."""


class _Sink:
    """Where one request's events go. A client that left is noticed on the write that can't reach it."""

    def __init__(self, writer):
        self.writer, self.gone = writer, False

    def send(self, event: str, **fields) -> bool:
        if not self.gone and not self.writer.is_closing():
            self.writer.write(json.dumps({"event": event, **fields}).encode() + b"\n")
        self.gone = self.gone or self.writer.is_closing()
        return not self.gone

    def end(self) -> None:
        self.send("end")
        self.gone = True
        self.writer.close()


class Service:
    def __init__(self, settings, *, client_factory=None, manager_factory=None, codex_factory=None, voice_factory=None,
                 web_factory=None, preflight=None, usage=None):
        self.s, self._factory, self._preflight, self._usage = settings, client_factory, preflight, usage
        self._manager_factory, self._codex_factory = manager_factory, codex_factory
        self._voice_factory, self._web_factory = voice_factory, web_factory
        self.hub, self.prefs = Hub(), Prefs(settings.prefs_file)
        self.connector = self.pc = self.outbox = self.brain = self.desk = self.office = self._server = None
        self.awareness = self.voice = self.web = None
        self.connector_state = "unreachable"
        self.lane = Lane()          # outlives every session, request and set of tools
        self._cli = self._env = None
        self._lock_fd = None
        self._bound = False
        self._ready, self._closed = asyncio.Event(), asyncio.Event()
        self._closing = False
        self._flush_lock = asyncio.Lock()
        self._kicked = asyncio.Event()
        self._handlers, self._writers, self._background = set(), set(), set()
        self._projects, self._projects_task = [], None
        self._local_ready = False
        self._closer = self._flush_task = None

    # --- start and stop -----------------------------------------------------------------------------------

    async def start(self) -> None:
        s = self.s
        # The SDK logs the text of frames it can't read, and v4.log never holds what was said, typed or read.
        logging.getLogger("claude_agent_sdk").setLevel(logging.CRITICAL + 1)
        s.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        s.data_dir.chmod(0o700)
        self._lock_fd = os.open(s.lock, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(self._lock_fd)
            self._lock_fd = None
            raise ServiceError("Jarvis v4 is already running.") from None
        try:
            await self._boot()
        except BaseException:
            await self.close()
            raise

    async def _boot(self) -> None:
        s = self.s
        self._cli, self._env = (self._preflight or (lambda: preflight(s)))()
        self.connector = Connector(s.connector_url, s.link_file)
        self.pc = Pc(self.connector)
        self.outbox = Outbox(s.queue_dir, self.connector.post_task, limit=s.queue_limit)
        self.brain = Brain(s, self._factory)
        board = Board(self.hub)
        self.desk = Desk(s, self.hub, board, self.brain, self.lane, record=self._record)
        self.office = Office(s, self.hub, self.prefs, self.connector, board, self.lane, make=self._make_manager,
                             record=self._record, remember=self.brain.remember)
        s.socket.unlink(missing_ok=True)     # the lock says nobody else owns it
        self._server = await asyncio.start_unix_server(self._handle, path=str(s.socket), limit=2**20)
        self._bound = True
        s.socket.chmod(0o600)
        loaded = await self._load()
        instructions, hands = loaded or ("", self._hands([]))
        self.office.start()
        failure = await self.brain.start(self._cli, self._env, hands, instructions)
        if failure is not None:
            LOG.warning("v4: %s", failure)
        self._local_ready = _local_speech()
        await self._parts()
        self._settings_row()
        self._flush_task = asyncio.create_task(self._flusher())
        self._background = {self._flush_task, asyncio.create_task(self._tools_loop())}
        self._kicked.set()
        self._ready.set()
        LOG.info("started model=%s connector=%s", s.model, self.connector_state)

    async def _parts(self) -> None:
        """The HUD, the front window and the voice. One that can't be had is left out. Nothing here turns voice on."""
        for name, make in (("awareness", self._make_awareness), ("voice", self._make_voice), ("web", self._make_web)):
            try:
                setattr(self, name, await make())
            except Exception as error:
                LOG.warning("%s is not available: %s", name, type(error).__name__)

    async def _make_awareness(self):
        from jarvis.v4.awareness import Awareness

        return Awareness(self.pc, self.hub, projects=lambda: self._projects)

    async def _make_voice(self):
        make = self._voice_factory
        if make is None:
            from jarvis.v4.voice.mode import VoiceMode as make
        return make(self)

    async def _make_web(self):
        make = self._web_factory
        if make is None:
            from jarvis.v4.web import Web as make
        web_ = make(self)
        if await web_.start():
            return web_
        LOG.warning("the HUD's port is taken")
        return None

    def _make_manager(self, provider: str, model: str, effort: str, prompt: str, hands):
        if provider == "codex":
            make = self._codex_factory
            if make is None:
                from jarvis.v4.codex import CodexManager as make
            return make(self.s, model=model, effort=effort, prompt=prompt, tools=list(hands.tools.values()),
                        call=hands.call)
        from jarvis.v4.manager import ClaudeManager

        return ClaudeManager(self.s, model=model, effort=effort, prompt=prompt, hands=hands, cli=self._cli,
                             env=self._env, factory=self._manager_factory)

    async def wait_closed(self) -> None:
        await self._closed.wait()

    def request_close(self) -> None:
        self._closer = self._closer or asyncio.create_task(self.close())

    async def close(self) -> None:
        if self._closing:
            await self._closed.wait()
            return
        self._closing = True
        try:
            await self._shutdown()
        finally:
            self._closed.set()

    async def _shutdown(self) -> None:
        """What takes requests first, then those that run, then what they stood on."""
        if self._server is not None:
            self._server.close()
        await _close(self.voice)
        if self.awareness is not None:
            self.awareness.stop()
        if self._projects_task is not None:
            self._projects_task.cancel()
            await asyncio.gather(self._projects_task, return_exceptions=True)
        if self.desk is not None:
            await self.desk.close()
        if self.office is not None:
            await self.office.close()
        self._kicked.set()
        for task in self._background:
            if task is not self._flush_task:
                task.cancel()
        await asyncio.gather(*self._background, return_exceptions=True)
        if self.outbox is not None:
            try:
                async with asyncio.timeout(3):
                    await self.outbox.flush()
            except Exception:
                pass
        await self.lane.close()
        if self.brain is not None:
            await self.brain.close()
        if self.pc is not None:
            await self.pc.close()
        if self.connector is not None:
            await self.connector.aclose()
        await _close(self.web)
        await asyncio.sleep(0)      # those who follow a request write its end before their connection goes
        for writer in list(self._writers):
            writer.close()
        for task in list(self._handlers):
            task.cancel()
        await asyncio.gather(*self._handlers, return_exceptions=True)
        if self._server is not None:
            try:
                async with asyncio.timeout(2):
                    await self._server.wait_closed()
            except TimeoutError:
                pass
        if self._bound:
            self.s.socket.unlink(missing_ok=True)
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None

    # --- the socket ---------------------------------------------------------------------------------------

    async def _handle(self, reader, writer) -> None:
        self._handlers.add(asyncio.current_task())
        self._writers.add(writer)
        sink = _Sink(writer)
        try:
            if _peer_uid(writer) != os.getuid():
                return
            await self._ready.wait()
            line = await reader.readline()
            if not line:
                return      # a probe: it connected and said nothing
            await self._dispatch(sink, line)
            sink.end()
        except (OSError, ValueError):
            pass
        finally:
            writer.close()
            self._writers.discard(writer)
            self._handlers.discard(asyncio.current_task())

    async def _dispatch(self, sink, line) -> None:
        """Answer one request. `say` streams, `stop` without a task's id is Ctrl-C's; the rest are commands."""
        try:
            request = json.loads(line)
        except ValueError:
            request = None
        op = request.get("op") if isinstance(request, dict) else None
        ident = request.get("id", "") if op == "stop" else ""
        if op == "say" and isinstance(request.get("text"), str) and request["text"].strip():
            if self._closing:
                sink.send("error", reason="stopped", outcome="stopped", message="Jarvis is stopping.")
            else:
                await self._say(sink, request["text"])
        elif op == "stop" and isinstance(ident, str) and (not ident or ident.startswith("vt_")):
            tasks = [task for task in self.desk.busy() if ident in ("", task.turn.clock.id)]
            await self.desk.stop(ident or None)
            loose = next((task.turn.loose for task in tasks if task.turn.loose), "")
            sink.send("stopped", was=bool(tasks), message=Result("stopped", reason="stopped", loose=loose).message)
        elif op == "shutdown":
            sink.send("bye")
            self.request_close()
        elif op == "status":
            sink.send("status", **await self._status())
        elif op == "timings" and type(request.get("limit", 10)) is int and 1 <= request.get("limit", 10) <= 1000:
            await self._timings(sink, request.get("limit", 10))
        elif isinstance(op, str) and op in COMMANDS and op != "say":
            del request["op"]
            sink.send("answer", **await self.command(op, **request))
        else:
            sink.send("error", reason="bad_request", outcome="failed", message="I didn't understand that request.")

    async def _say(self, sink, text: str) -> None:
        """One request, followed to its answer and then to the end of what it handed over."""
        ready = self.brain.free
        task = self.desk.submit(text, emit=sink.send)
        if task in self.desk.queue or not ready:        # a client can only stop its own request once it has the id
            task.turn.started = sink.send("started", id=task.turn.clock.id, session="waiting", task=task.id)
        result = await asyncio.shield(task.done)
        if result.outcome == "done":
            sink.send("reply", text=result.text, outcome="done")
        else:
            sink.send("error", reason=result.reason, outcome=result.outcome, message=result.message)
        left = len(task.hands)
        if left:
            sink.send("watching", threads=[])
        while left:
            item = await task.feed.get()
            if item is None:
                left -= 1
                continue
            event, fields = item
            if sink.send(event, **fields) and event == "report":
                self.office.reports.shown(fields["id"])

    async def _status(self) -> dict:
        session, spare = self.brain.states()
        if session == "ready" and self.desk.running:
            session = "busy"
        if self._usage is None:
            from jarvis.v3.claude_usage import read_windows

            self._usage = read_windows
        usage = await asyncio.to_thread(self._usage)
        reports = []
        for row in self.office.reports.to_show():       # last: each is handed out once
            job = self.office.book.jobs.get(row["job"])
            reports.append({"title": job.title if job else "Jarvis", "reason": row["kind"], "text": row["text"],
                            "link": job.link if job else None})
        return {"model": self.s.model, "effort": self.s.effort, "session": session, "spare": spare,
                "turns": self.brain.turns, "contextTokens": self.brain.context, "connector": self.connector_state,
                "pcTools": self.brain.hands.has_pc, "watching": self.office.watcher.count, "reports": reports,
                "unsent": len(self.outbox.pending()), "usage": usage}

    async def _timings(self, sink, limit: int) -> None:
        async with self._flush_lock:     # a record being sent right now is counted once
            pass
        entries = await self.connector.task_logs(limit)
        unsent = self.outbox.pending()
        if entries is None:
            source, rows = "local", unsent[::-1][:limit]
        else:       # the connector files them under kind "task" and keeps the record's own kind as taskKind
            source = "connector"
            rows = [{**{key: value for key, value in row.items() if key in FIELDS}, "kind": row.get("taskKind")}
                    for row in entries]
        sink.send("timings", source=source, unsent=len(unsent), entries=rows)

    # --- commands -----------------------------------------------------------------------------------------

    async def command(self, op: str, /, **fields) -> dict:
        """One command from the owner: `{"ok", "message", ...}`. Never raises, and nothing here approves anything."""
        try:
            known = COMMANDS.get(op) if isinstance(op, str) else None
            if known is None:
                raise Refused("There is no such command.")
            if self._closing or not self._ready.is_set():
                raise Refused("Jarvis is stopping." if self._closing else "Jarvis is still starting.")
            run, types = known
            for key, value in fields.items():
                kinds, needed = types.get(key, ((), False))
                if type(value) not in kinds and not (value is None and not needed and kinds):
                    raise Refused(f"`{key}` isn't right for `{op}`.")
            fields = {key: value for key, value in fields.items() if value is not None}
            missing = [key for key, (_kinds, needed) in types.items() if needed and key not in fields]
            if missing:
                raise Refused(f"`{op}` needs `{missing[0]}`.")
            answer = await run(self, **fields)
            return {"ok": True, "message": "Done.", **(answer if isinstance(answer, dict) else {"message": answer})}
        except (Refused, ValueError) as error:
            said = str(error) or "That isn't right."
            said += "" if said.endswith((".", "?", "!")) else "."
            return {"ok": False, "message": said[:1].upper() + said[1:]}
        except Exception as error:
            LOG.warning("command broke: %s", type(error).__name__)
            return {"ok": False, "message": "Jarvis hit an error. It may still have been done, so check first."}

    async def _do_state(self) -> dict:
        self._settings_row()
        return {"state": self.hub.snapshot()}

    async def _do_say(self, text: str) -> dict:
        return {"id": self.desk.submit(_words(text)).id}

    async def _do_stop(self, id: str | None = None) -> str:
        """Without an id, every request at the desk. Jobs go on: each of those is stopped by its own id."""
        if id is not None:
            return await self._stop_one(id)
        stopped = await self.desk.stop()
        return f"Stopped {', '.join(stopped)}." if stopped else "No requests were running."

    async def _stop_one(self, id: str) -> str:
        if id[:1] == "T":
            task = next((task for task in self.desk.busy() if task.id == id), None)
            if task is None:
                raise Refused(f"{id[:40]} isn't running.")
            await self.desk.stop(id)
            loose = Result("stopped", reason="stopped", loose=task.turn.loose).message if task.turn.loose else ""
            return loose or f"{id} is stopped."
        said = await self.office.stop(id)
        if said is None:
            raise Refused(f"There is no task or job {id[:40]}.")
        return said

    async def _do_steer(self, id: str, text: str) -> str:
        text = _words(text)
        if id[:1] == "T":
            if not self.desk.steer(id, text):
                raise Refused(f"{id[:40]} isn't running. Ask for this as a new request.")
            return f"{id} has that now."
        said = await self.office.steer(id, text)
        if said is None:
            raise Refused(f"There is no task or job {id[:40]}.")
        return said

    async def _do_voice(self, on: bool, engine: str | None = None) -> str:
        voice = self._voice()
        if not on:
            await voice.stop()
            return "Voice is off."
        self._settings_row()
        self._read_projects()
        problem = await voice.start(engine)
        if problem and engine == "cloud" and problem != TURNED_OFF:
            # He is not left without a voice because GPT-Live can't run.
            problem = f"{problem} {await voice.stay_local()}"
        if problem:
            raise Refused(problem)
        if engine is not None:
            self.prefs.update(voiceEngine=engine)
            self._settings_row()
        return f"Voice is on: {ENGINES[self.hub.get('voice')['engine'] or 'local']}. {voice.instead}".strip()

    async def _do_mute(self, mic: bool | None = None, speaker: bool | None = None) -> str:
        if mic is None and speaker is None:
            raise Refused("Say what to mute: `mic` or `speaker`.")
        await self._voice().mute(mic=mic, speaker=speaker)
        return "Done."

    async def _do_hush(self) -> str:
        await self._voice().hush()
        return "Quiet."

    async def _do_manager(self, provider: str, model: str | None = None, effort: str | None = None) -> str:
        choices, now = MANAGERS.get(provider), self.prefs.get()
        if choices is None:
            raise Refused(f"The manager must be one of {', '.join(MANAGERS)}.")
        same = provider == now["managerProvider"]
        model = model or (now["managerModel"] if same else choices["models"][0])
        kept = now["managerEffort"] if now["managerEffort"] in choices["efforts"] else choices["efforts"][-1]
        effort = effort or kept
        await self.office.set_manager(provider, model, effort)
        row = self.hub.get("manager")
        if (row["provider"], row["model"], row["effort"]) != (provider, model, effort):
            raise Refused("Another manager was chosen meanwhile.")
        if row["state"] == "down":
            raise Refused(f"It is chosen, but it isn't running. {row['note']}".strip())
        return f"The manager is {provider}, {model}, {effort} effort."

    async def _do_settings(self, **fields) -> str:
        if not fields:
            raise Refused("Say which setting to change.")
        self.prefs.update(**fields)
        self._settings_row()
        return "Saved."

    async def _do_read(self, id: str) -> str:
        if not self.office.reports.known(id):
            raise Refused("There is no such report.")
        self.office.reports.heard(id)
        return "Marked as read."

    async def _do_withdraw(self, id: str) -> str:
        if not self.desk.withdraw(id):
            raise Refused("There is no such approval waiting.")
        return "Withdrawn. It only happens if you had already approved it."

    async def _do_open(self, id: str) -> str:
        """Only the HUD, or a link the state already shows: a held approval's or a job's."""
        if id == "hud":
            url, start = self._hud()["url"], opening.open_hud
        else:
            rows = [*self.hub.get("approvals"), *self.hub.get("jobs")]
            url, start = next((row["link"] for row in rows if row["id"] == id), None), opening.open_link
            if not web(url):
                raise Refused("There is no link to open for that.")
        if not await asyncio.to_thread(start, url):
            raise Refused("The PC couldn't open it.")
        return "Opened on the PC."

    def _hud(self) -> dict:
        if self.web is None:
            raise Refused("The HUD isn't running. Its port may be taken.")
        return {"url": self.web.url}

    async def _do_hud(self) -> dict:
        """For the socket, which only his own programs reach. The HUD's server refuses it: the address holds the key."""
        return self._hud()

    def _voice(self):
        if self.voice is None:
            raise Refused("Voice isn't available in this Jarvis.")
        return self.voice

    def _settings_row(self) -> None:
        now = self.prefs.get()      # the key's file is written by `jarvis v4 voice key`, so it is looked at each time
        self.hub.set("settings", {**{key: now[key] for key in VOICE_SETTINGS}, "keySet": read_key(self.s) is not None,
                                  "localReady": self._local_ready})

    # --- the desk's own tools -----------------------------------------------------------------------------

    def _hands(self, tools: list[dict]) -> Hands:
        """The PC, and what is Jarvis's own. T3 is the manager's."""
        own = [(HAND_OVER, self._hand_over), (RUNNING, self._running), (STOP_TASK, self._stop_task),
               (STEER_TASK, self._steer_task)]
        only = {row["name"] for row in tools} - T3_TOOLS
        return Hands(self.connector, self.s, tools, self.lane, self.pc, only=only, local=own)

    async def _hand_over(self, turn, arguments) -> str:
        task = next((task for task in self.desk.running if task.turn is turn), None)
        id = self.office.hand(words(arguments, "request", TEXT_LIMIT), origin=task,
                              context=task.context if task else "")
        return f"The manager has it as {id}. Its answer reaches the owner by itself, so don't wait for it."

    async def _running(self, turn, _arguments) -> str:
        state = self.hub.snapshot()
        busy = [{**{key: row[key] for key in ("id", "kind", "text", "state", "step")}, "this": row["id"] == turn.id}
                for row in state["tasks"] if row["state"] in BUSY_STATES]
        jobs = [{key: row[key] for key in ("id", "title", "project", "state", "after", "last", "question", "stopAsked")}
                for row in state["jobs"]]
        held = [{key: row[key] for key in ("id", "task", "summary")} for row in state["approvals"]]
        return json.dumps({"requests": busy, "jobs": jobs, "manager": state["manager"].get("state"), "approvals": held,
                           "reports he hasn't heard": [row["text"] for row in self.office.reports.unread()]},
                          ensure_ascii=False)

    async def _stop_task(self, turn, arguments) -> str:
        return await self._stop_one(self._other(turn, arguments))

    async def _steer_task(self, turn, arguments) -> str:
        return await self._do_steer(self._other(turn, arguments), words(arguments, "text", TEXT_LIMIT))

    @staticmethod
    def _other(turn, arguments) -> str:
        id = words(arguments, "id", 40)
        if id == turn.id:
            raise Refused(f"{id} is this request itself.")
        return id

    # --- background work ----------------------------------------------------------------------------------

    def _record(self, record: dict) -> None:
        try:
            self.outbox.put(record)
        except ValueError:
            LOG.warning("a timing record broke the contract")
            return
        self._kicked.set()

    async def _flusher(self) -> None:
        while not self._closing:        # an exit between sends, not in the middle of one
            try:
                await asyncio.wait_for(self._kicked.wait(), self.s.flush_s)
            except TimeoutError:
                pass
            self._kicked.clear()
            async with self._flush_lock:
                try:
                    await self.outbox.flush()
                except Exception:
                    LOG.warning("sending timing records failed")

    async def _load(self):
        """The connector's instructions and the desk's tools, or None, with `connector_state` saying why not."""
        if not self.connector.linked():
            self.connector_state = "not_linked"
            return None
        try:
            instructions, tools = await self.connector.tools()
        except ConnectorError as error:
            self.connector_state = "not_linked" if error.code == "not_linked" else "unreachable"
            return None
        self.connector_state = "ok"
        self.office.offer(tools)
        return instructions, self._hands(tools)

    async def _tools_loop(self) -> None:
        while True:
            await asyncio.sleep(self.s.tools_refresh_s if self.brain.hands.has_pc else self.s.tools_retry_s)
            loaded = await self._load()
            if loaded is not None and loaded[1].signature != self.brain.hands.signature:
                self.brain.replace(loaded[1], loaded[0])
                LOG.info("tools changed pc=%s", loaded[1].has_pc)
            self.brain.top_up()

    def _read_projects(self) -> None:
        """The project names, so the front window's title can be matched to one. Read when voice turns on."""
        async def read():
            try:
                rows = json.loads(first_text(await self.connector.call("list_projects", {}, timeout=15.0)))
                self._projects = [str(row.get("registryName") or row.get("title") or "") for row in rows]
            except (ConnectorError, ValueError, TypeError, AttributeError):
                pass

        if self._projects_task is None or self._projects_task.done():
            self._projects_task = asyncio.create_task(read())


_TEXT, _MAYBE, _SWITCH, _MAYBE_SWITCH = ((str,), True), ((str,), False), ((bool,), True), ((bool,), False)
_MAYBE_WHOLE = (int,), False
# op -> (what does it, {field: (types, needed)}). Anything that isn't here is refused, approving included.
COMMANDS = {
    "state": (Service._do_state, {}),
    "say": (Service._do_say, {"text": _TEXT}),
    "stop": (Service._do_stop, {"id": _MAYBE}),
    "steer": (Service._do_steer, {"id": _TEXT, "text": _TEXT}),
    "voice": (Service._do_voice, {"on": _SWITCH, "engine": _MAYBE}),
    "mute": (Service._do_mute, {"mic": _MAYBE_SWITCH, "speaker": _MAYBE_SWITCH}),
    "hush": (Service._do_hush, {}),
    "manager": (Service._do_manager, {"provider": _TEXT, "model": _MAYBE, "effort": _MAYBE}),
    "settings": (Service._do_settings, {"cloudAllowed": _MAYBE_SWITCH, "voice": _MAYBE, "voiceId": _MAYBE,
                                        "voiceDescription": _MAYBE, "usdLimit": ((int, float), False),
                                        "idleSeconds": _MAYBE_WHOLE, "maxMinutes": _MAYBE_WHOLE,
                                        "openMic": _MAYBE_SWITCH, "talkKey": _MAYBE}),
    "read": (Service._do_read, {"id": _TEXT}),
    "withdraw": (Service._do_withdraw, {"id": _TEXT}),
    "open": (Service._do_open, {"id": _TEXT}),
    "hud": (Service._do_hud, {}),
}


def _words(text: str) -> str:
    if not text.strip():
        raise Refused("There were no words in that.")
    if len(text) > TEXT_LIMIT:
        raise Refused(f"That is too long: {TEXT_LIMIT} characters at most.")
    return text


def _local_speech() -> bool:
    """Whether the local engines are installed. Loading them to be sure takes seconds, so that waits for voice."""
    return all(find_spec(name) is not None for name in ("faster_whisper", "kokoro_onnx"))


async def _close(part) -> None:
    """The voice or the HUD. Whatever goes wrong with it, the rest of Jarvis still ends."""
    if part is not None:
        try:
            await part.close()
        except Exception as error:
            LOG.warning("%s didn't close: %s", type(part).__name__, type(error).__name__)


def _peer_uid(writer) -> int:
    creds = writer.get_extra_info("socket").getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", creds)[1]


def run(settings) -> int:
    """`jarvis v4 serve`: run until told to stop. Failures to start are one plain line starting `v4: `."""
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)     # it logs every request, address included

    async def main() -> int:
        service = Service(settings)
        try:
            await service.start()
        except (ServiceError, BrainError) as error:
            print(f"v4: {error}", file=sys.stderr, flush=True)
            return 1
        except Exception:
            LOG.exception("start failed")
            print("v4: Jarvis v4 could not start.", file=sys.stderr, flush=True)
            return 1
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, service.request_close)
        await service.wait_closed()
        return 0

    return asyncio.run(main())
