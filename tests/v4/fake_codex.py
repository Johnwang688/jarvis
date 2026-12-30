"""A scripted stand-in for `codex app-server` over stdio. It never leaves this computer and knows no model.

`python fake_codex.py FOLDER` plays FOLDER/script.json and writes what it was sent to FOLDER/log.jsonl:

    {"turns": [[step, ...], ...], "config": {...}, "thread": {...}, "account": {...}, "auth": "chatgpt",
     "refuse": ["method"], "mute": ["method"], "stubborn": false, "lapsed": false}

`config`, `thread` and `account` replace fields of the usual answers. Each turn/start, in any process, takes the next
turn. Steps:

    ["say", text]  ["words", text]  ["think"]  ["usage", input, cached, output]  ["item", type]
    ["note", method, params]
    ["call", [tool, arguments], ...]   sent together, then all the answers are awaited
    ["ask", method, params]            a request, and its answer is awaited; "bare" at the end leaves out the turn
    ["pause", seconds]  ["fail", error]  ["die"]  ["hang"]  ["deaf"]  ["steer"]  ["no_steer"]
    ["early"]                          only first: talk before answering turn/start
"""

import base64
import json
import os
from pathlib import Path
import signal
import sys
import time
import tomllib

ROOT = Path(sys.argv[1])
SCRIPT = json.loads((ROOT / "script.json").read_text())
THREAD = f"thread-{os.getpid()}"
ACCOUNT = "account-fixture"


class Interrupted(Exception):
    pass


def token(number=0) -> str:
    claims = {"n": number,
              "https://api.openai.com/auth": {"chatgpt_account_id": ACCOUNT, "chatgpt_plan_type": "fixture"}}
    return f"fake.{base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b'=').decode()}.token"


def merged(base: dict, changes: dict) -> dict:
    out = dict(base)
    for key, value in changes.items():
        out[key] = merged(out[key], value) if isinstance(value, dict) and isinstance(out.get(key), dict) else value
    return out


def log(**row) -> None:
    with (ROOT / "log.jsonl").open("a") as stream:
        stream.write(json.dumps({"pid": os.getpid(), **row}) + "\n")


def write(**message) -> None:
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


class Server:
    def __init__(self):
        self.turn, self.deaf, self.asked, self.items = None, False, 0, 0
        self.total = [0, 0, 0]
        self.start = {}

    def read(self) -> dict:
        line = sys.stdin.readline()
        if not line:
            sys.exit(0)
        message = json.loads(line)
        log(got=message)
        return message

    def serve(self) -> None:
        while True:
            self.handle(self.read())

    def handle(self, message) -> None:
        method, params, ident = message.get("method"), message.get("params") or {}, message.get("id")
        if method is None or ident is None or method in SCRIPT.get("mute", ()):
            return
        if method in SCRIPT.get("refuse", ()):
            write(id=ident, error={"code": -32600, "message": "refused by the script"})
        elif method == "turn/start":
            self.play(ident, params)
        elif method == "turn/interrupt":
            write(id=ident, result={})
            if self.turn == params["turnId"] and not self.deaf:
                raise Interrupted
        elif method == "turn/steer":
            write(id=ident, error={"code": -32600, "message": "no active turn to steer"})
        else:
            write(id=ident, result=self.answer(method, params))

    def answer(self, method, params) -> dict:
        if method == "getAuthStatus":
            lapsed = params["refreshToken"] and SCRIPT.get("lapsed")
            return {"authMethod": None if lapsed else SCRIPT.get("auth", "chatgpt"), "requiresOpenaiAuth": True,
                    "authToken": token(1 if params["refreshToken"] else 0)}
        if method == "account/login/start":
            return {"type": "chatgptAuthTokens"}
        if method == "account/read":
            return {"account": SCRIPT.get("account", {"type": "chatgpt"}), "requiresOpenaiAuth": True}
        if method == "config/read":
            written = tomllib.loads((Path(os.environ["CODEX_HOME"]) / "config.toml").read_text())
            usual = {"mcp_servers": {}, "plugins": {}, **written}
            return {"origins": {}, "config": merged(usual, SCRIPT.get("config", {}))}
        if method == "thread/start":
            log(cwd=os.getcwd(), files=os.listdir(), env=sorted(os.environ), home=os.environ["CODEX_HOME"])
            return merged({
                "isolatedDynamicTools": params["isolatedDynamicTools"], "model": params["model"],
                "modelProvider": params["modelProvider"], "reasoningEffort": params["config"]["model_reasoning_effort"],
                "approvalPolicy": params["approvalPolicy"], "approvalsReviewer": "user", "cwd": params["cwd"],
                "sandbox": {"type": "readOnly", "networkAccess": False}, "instructionSources": [],
                "thread": {"id": THREAD, "ephemeral": params["ephemeral"], "environments": params["environments"]}},
                SCRIPT.get("thread", {}))
        return {}

    def note(self, method, **params) -> None:
        write(method=method, params={"threadId": THREAD, "turnId": self.turn, **params})

    def wait_for(self, wanted: set) -> None:
        """Read until every one of these requests of ours has its answer."""
        while wanted:
            message = self.read()
            if "method" in message:
                self.handle(message)
            else:
                wanted.discard(message["id"])

    def request(self, method, params) -> str:
        self.asked += 1
        ident = f"server-{os.getpid()}-{self.asked}"
        write(id=ident, method=method, params=params)
        return ident

    def play(self, ident, _params) -> None:
        with (ROOT / "taken").open("a") as stream:
            stream.write(".")
        number = (ROOT / "taken").stat().st_size
        steps = SCRIPT["turns"][number - 1] if number <= len(SCRIPT["turns"]) else [["say", "The script is over."]]
        self.turn, self.deaf = f"turn-{number}", False
        reply = {"id": ident, "result": {"turn": {"id": self.turn, "items": [], "status": "inProgress"}}}
        early = bool(steps) and steps[0] == ["early"]
        if not early:
            write(**reply)
        write(method="turn/started", params={"threadId": THREAD, "turn": {"id": self.turn}})
        status, error = "completed", None
        try:
            for index, step in enumerate(steps[early:]):
                if step[0] == "fail":
                    status, error = "failed", step[1]
                    break
                self.step(*step)
                if early and index == 0:
                    write(**reply)
        except Interrupted:
            status = "interrupted"
        ended, self.turn = self.turn, None
        write(method="turn/completed", params={"threadId": THREAD, "turn": {
            "id": ended, "items": [], "status": status, "error": error}})

    def step(self, kind, *rest) -> None:
        self.items += 1
        name = f"item-{self.items}"
        if kind in ("say", "words"):
            self.note("item/started", item={"type": "agentMessage", "id": name, "text": ""})
            half = len(rest[0]) // 2
            for part in (rest[0][:half], rest[0][half:]):
                self.note("item/agentMessage/delta", itemId=name, delta=part)
            if kind == "say":
                self.note("item/completed", item={"type": "agentMessage", "id": name, "text": rest[0]})
        elif kind == "think":
            self.note("item/started", item={"type": "reasoning", "id": name})
        elif kind == "item":
            self.note("item/started", item={"type": rest[0], "id": name})
        elif kind == "note":
            self.note(rest[0], **rest[1])
        elif kind == "usage":
            self.total = [old + new for old, new in zip(self.total, rest)]
            total = dict(zip(("inputTokens", "cachedInputTokens", "outputTokens"), self.total))
            for _ in range(2):      # the same totals twice, as Codex may
                self.note("thread/tokenUsage/updated", tokenUsage={"total": total, "last": {}})
        elif kind == "call":
            self.wait_for({self.request("item/tool/call", {
                "threadId": THREAD, "turnId": self.turn, "callId": f"{name}-{index}", "tool": tool,
                "arguments": arguments, **(extra[0] if extra else {})})
                for index, (tool, arguments, *extra) in enumerate(rest)})
        elif kind == "ask":
            named = {} if rest[2:] else {"threadId": THREAD, "turnId": self.turn}
            self.wait_for({self.request(rest[0], {**named, **rest[1]})})
        elif kind == "pause":
            time.sleep(rest[0])
        elif kind == "die":
            os._exit(3)
        elif kind in ("hang", "deaf"):
            self.deaf = kind == "deaf"
            log(hanging=True)
            while True:
                self.handle(self.read())
        elif kind in ("steer", "no_steer"):
            while (message := self.read()).get("method") != "turn/steer":
                self.handle(message)
            if kind == "steer":
                write(id=message["id"], result={"turnId": self.turn})
            else:
                self.handle(message)


if __name__ == "__main__":
    if SCRIPT.get("stubborn"):
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    else:
        signal.signal(signal.SIGINT, signal.SIG_DFL)
    log(began=True)
    Server().serve()
