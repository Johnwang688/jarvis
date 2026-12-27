"""An in-process Claude client. Tests script each turn as steps of text and tool calls.

A script is a list of steps, or an async generator function (client, text) yielding SDK messages.
A step is `say("...")`, `use(("click", {...}), ...)`, `hang()` or `crash()`.
"""

import asyncio
from collections import deque
from itertools import count

from claude_agent_sdk import ResultMessage, StreamEvent
from claude_agent_sdk._internal.sdk_mcp_bridge import SdkMcpBridge

PREFIX = "mcp__jarvis__"
USAGE = {"input_tokens": 2, "cache_creation_input_tokens": 30, "cache_read_input_tokens": 500}


def say(text, **usage):
    return {"text": text, "usage": usage}


def use(*calls, text="", **usage):
    return {"calls": calls, "text": text, "usage": usage}


def hang():
    return {"hang": True}


def crash():
    return {"crash": True}


def frame(kind, **fields):
    return StreamEvent("event", "sdk-session", {"type": kind, **fields})


def result(text="", *, is_error=False, **fields):
    return ResultMessage("success", 1, 1, is_error, 1, "sdk-session", result=text,
                         usage={**USAGE, "output_tokens": 7}, **fields)


class FakeClaude:
    """The `client_factory`. `clients` holds every session opened, oldest first."""

    def __init__(self, *turns, connect=None):
        self.turns = deque(turns)
        self.connect_hook = connect     # async function(client), may raise or wait
        self.clients = []
        self.step_delay = 0.01

    def __call__(self, options):
        client = FakeClient(options, self)
        self.clients.append(client)
        return client

    @property
    def queries(self):
        return [text for client in self.clients for text in client.queries]


class FakeClient:
    _ids = count(1)

    def __init__(self, options, factory):
        self.options, self.factory = options, factory
        self.number = len(factory.clients) + 1
        self.queries, self.results, self.interrupts = [], [], 0
        self.connected = self.disconnected = False
        self.interrupted = asyncio.Event()
        self.bridge = SdkMcpBridge("jarvis", options.mcp_servers["jarvis"]["instance"])

    async def connect(self):
        if self.factory.connect_hook is not None:
            await self.factory.connect_hook(self)
        await self._rpc("initialize", protocolVersion="2025-11-25", capabilities={},
                        clientInfo={"name": "fixture", "version": "1"})
        await self.bridge.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.connected = True

    async def tools(self):
        return (await self._rpc("tools/list"))["tools"]

    async def query(self, text):
        if self.disconnected:
            raise RuntimeError("query after disconnect")
        self.queries.append(text)
        self.interrupted.clear()
        self.script = self.factory.turns.popleft() if self.factory.turns else [say("Done.")]

    async def receive_response(self):
        script = self.script
        messages = script(self, self.queries[-1]) if callable(script) else self._play(script)
        async for message in messages:
            yield message

    async def interrupt(self):
        self.interrupts += 1
        self.interrupted.set()

    async def disconnect(self):
        self.disconnected = True
        await self.bridge.aclose()

    async def _play(self, steps):
        text = ""
        for step in steps:
            if step.get("crash"):
                raise RuntimeError("the CLI process died")
            if step.get("hang"):
                await self.interrupted.wait()
            if self.interrupted.is_set():
                yield result("")
                return
            text = step["text"]
            usage = {**USAGE, **step["usage"]}
            await asyncio.sleep(self.factory.step_delay)
            yield frame("message_start", message={"id": f"msg_{next(self._ids)}", "usage": {**usage, "output_tokens": 1}})
            if text:
                yield frame("content_block_start", content_block={"type": "text", "text": ""})
                yield frame("content_block_delta", delta={"type": "text_delta", "text": text})
            calls = step.get("calls", ())
            for name, _arguments in calls:
                yield frame("content_block_start", content_block={"type": "tool_use", "name": PREFIX + name})
            yield frame("message_delta", delta={"stop_reason": "tool_use" if calls else "end_turn"},
                        usage={"output_tokens": usage.get("output_tokens", 40)})
            yield frame("message_stop")
            # The CLI runs one step's calls in order, each after the one before it returned.
            for name, arguments in calls:
                self.results.append(await self.call(name, arguments))
        if self.interrupted.is_set():
            yield result("")
            return
        yield result(text)

    async def call(self, name, arguments):
        return await self._rpc("tools/call", name=name, arguments=arguments)

    async def _rpc(self, method, **params):
        response = await self.bridge.handle({"jsonrpc": "2.0", "id": next(self._ids), "method": method,
                                             "params": params})
        if "error" in response:
            raise RuntimeError(response["error"]["message"])
        return response["result"]
