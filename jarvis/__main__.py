"""The `jarvis` command."""

from __future__ import annotations

import sys

if __name__ == "__main__" and sys.argv[1:2] in (["agentd"], ["agent"], ["brain"]):
    from .v3.cli import main as v3_main

    sys.exit(v3_main(sys.argv[1:]))

if sys.argv[1:2] == ["v4"] and (__name__ == "__main__" or sys.argv[0].endswith("/jarvis")):
    # Before the heavy imports below: every `jarvis v4 say` pays for them otherwise. The installed command
    # imports this module instead of running it, so its name is checked too.
    from .v4.cli import main as v4_main

    sys.exit(v4_main(sys.argv[2:]))

if sys.argv[1:2] == ["heavy"] and (__name__ == "__main__" or sys.argv[0].endswith("/jarvis")):
    # The same here: a job may wait its turn for an hour, and should not hold those imports in memory meanwhile.
    from .v3.heavy import main as heavy_main

    sys.exit(heavy_main(sys.argv[1:]))

import argparse
import json
import threading

from rich.console import Console
from rich.markup import escape
from rich.table import Table

from . import __version__
from . import agent as agent_mod
from . import agentbench as agentbench_mod
from . import cadbench as cadbench_mod
from . import bench as bench_mod
from . import config, permissions, sessions, tools
from . import vocabbench as vocab_mod
from .tools.secrets import tool_args_for_display

console = Console()


def _make_reader():
    """Interactive line reader.

    prompt_toolkit handles bracketed paste — a pasted multi-line message lands
    in one buffer and submits as one turn, instead of each line becoming its
    own turn (which mangles the conversation). Falls back to plain input when
    stdin is not a terminal.
    """
    try:
        from prompt_toolkit import PromptSession
        from prompt_toolkit.formatted_text import ANSI
        from prompt_toolkit.history import FileHistory

        if not sys.stdin.isatty():
            raise RuntimeError("not a tty")

        session = PromptSession(
            history=FileHistory(str(config.REPO_ROOT / ".jarvis_history"))
        )
        return lambda: session.prompt(ANSI("\n\x1b[1;32myou\x1b[0m "))
    except Exception:
        return lambda: console.input("\n[bold green]you[/bold green] ")


def _approve(tool: tools.Tool, args: dict) -> bool:
    # A background task's approval lands here on the task's own thread — but
    # stdin belongs to the REPL, and two threads reading one terminal
    # interleave into nonsense. Deny with a note instead of prompting; the
    # face and daemon are the surfaces that can answer background questions.
    # (Foreground work is untouched: everything else calls this on the main
    # thread — run_subagent is synchronous and parallel dispatch never runs a
    # dangerous tool.)
    if threading.current_thread() is not threading.main_thread():
        from . import runtime

        who = f" from {runtime.origin()}" if runtime.origin() else ""
        console.print(
            f"[dim]background request{who} for {tool.name} denied — the "
            f"terminal prompt cannot be shared; use the face or daemon for "
            f"approvable background tasks[/dim]"
        )
        return False
    console.print()
    console.print(f"[yellow]{tool.name}[/yellow] wants to run:")
    for key, value in args.items():
        console.print(f"  [dim]{key}:[/dim] {value}")
    try:
        answer = console.input(
            "[bold]Allow? [y/N/a][/bold] [dim](a = always: allowlist this so it stops asking)[/dim] "
        ).strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    if answer in ("a", "always"):
        try:
            entry = permissions.add_allow(tool.name, args)
        except permissions.NotAllowlistable as exc:
            # Approved this once, but not turned into a standing rule — say so
            # rather than letting the owner believe they will stop being asked.
            console.print(f"[dim]  approved once; not allowlisted: {exc}[/dim]")
        else:
            console.print(f"[dim]  allowlisted: {entry} ({config.ALLOWLIST_PATH})[/dim]")
        return True
    return answer in ("y", "yes")


def _pick_session(args, surface: str) -> sessions.Session | None:
    """Which conversation this invocation continues, if any.

    Default is a fresh session, not the last one: resuming silently is how you
    end up talking into a transcript you have forgotten the contents of. The
    recent-session titles are in Jarvis's context either way, so a new session
    still knows the old ones exist.
    """
    chosen = getattr(args, "resume", None)
    if chosen:
        session = sessions.load(chosen)
        if session is None:
            raise RuntimeError(f"no session {chosen!r} — try: jarvis sessions")
        return session
    if getattr(args, "continue_", False):
        session = sessions.latest()
        if session is None:
            console.print("[dim]no earlier session to continue — starting a new one[/dim]")
        return session or sessions.new(surface)
    return sessions.new(surface)


def _make_agent(model: str | None, session: sessions.Session | None = None) -> agent_mod.Agent:
    def on_event(kind: str, data) -> None:
        if kind == "tool_start":
            name, raw = data
            # Escaped: a withheld value reads `[redacted]`, which is markup.
            console.print(f"[dim]  → {escape(name)}({escape(tool_args_for_display(raw)[:120])})[/dim]")
        elif kind == "context" and data.saved > 500:
            bits = []
            if data.images_evicted:
                bits.append(f"{data.images_evicted} image(s)")
            if data.results_truncated:
                bits.append(f"{data.results_truncated} result(s)")
            if data.messages_compacted:
                bits.append(f"compacted {data.messages_compacted} msgs")
            console.print(f"[dim]  ⤷ context: freed ~{data.saved:,} tokens ({', '.join(bits)})[/dim]")
        elif kind == "text" and data:
            console.print(f"\n[bold cyan]jarvis[/bold cyan] {data}")
        elif kind == "interim_text" and data:
            # said on the way to a tool call, not the finished reply
            console.print(f"\n[cyan]jarvis[/cyan] [dim]{data}[/dim]")

    return agent_mod.Agent(
        model=model, approve=permissions.gate(_approve), on_event=on_event, session=session
    )


def cmd_chat(args) -> int:
    session = _pick_session(args, "chat")
    jarvis = _make_agent(args.model, session)
    console.print(f"[dim]model: {jarvis.model} · {len(jarvis.tool_specs)} tools · Ctrl-D to exit[/dim]")
    if session is not None:
        resumed = f" · resuming {session.turns} turn(s)" if session.turns else ""
        console.print(f"[dim]session: {session.id} {session.title!r}{resumed}[/dim]")

    read_input = _make_reader()
    session_cost = 0.0
    try:
        while True:
            try:
                user_input = read_input().strip()
            except (EOFError, KeyboardInterrupt):
                console.print(f"\n[dim]session cost: ${session_cost:.4f}[/dim]")
                return 0
            if not user_input:
                continue
            if user_input in ("exit", "quit"):
                console.print(f"[dim]session cost: ${session_cost:.4f}[/dim]")
                return 0

            try:
                turn = jarvis.run_turn(user_input)
            except Exception as exc:
                console.print(f"[red]error:[/red] {exc}")
                continue

            session_cost += turn.cost_usd
            console.print(
                f"[dim]  {turn.steps} step(s) · {turn.latency_s:.1f}s · "
                f"${turn.cost_usd:.4f} · session ${session_cost:.4f}[/dim]"
            )
    finally:
        _stop_browser("chat")
        sessions.drain_titles()


def _stop_browser(trace_name: str) -> None:
    # A browser left running dies with an EPIPE tantrum from the Node driver
    # when the process exits underneath it. stop() is a no-op if no browser
    # tool ever ran this session.
    from .browser import SESSION

    SESSION.stop(trace_name=trace_name)


def cmd_ask(args) -> int:
    jarvis = _make_agent(args.model)
    try:
        turn = jarvis.run_turn(" ".join(args.prompt))
    finally:
        _stop_browser("ask")
    console.print(f"[dim]{turn.steps} step(s) · {turn.latency_s:.1f}s · ${turn.cost_usd:.4f}[/dim]")
    return 0


FAMILIES = {"tools": bench_mod, "vocab": vocab_mod, "agent": agentbench_mod,
            "cad": cadbench_mod}


def cmd_bench(args) -> int:
    mod = FAMILIES[getattr(args, "family", "tools")]
    roster = args.models or mod.DEFAULT_ROSTER
    tasks = mod.TASKS
    if args.task:
        tasks = [t for t in tasks if t.name in args.task]
        if not tasks:
            console.print(f"[red]no task named {args.task}[/red]")
            return 1

    console.print(f"[dim]{len(roster)} model(s) × {len(tasks)} task(s)[/dim]\n")

    summary = []
    graded: dict[str, list] = {}
    for model in roster:
        table = Table(title=model, title_style="bold cyan", header_style="dim")
        table.add_column("task")
        table.add_column("tests", style="dim")
        table.add_column("ok", justify="center")
        table.add_column("calls", style="dim")
        table.add_column("s", justify="right")
        table.add_column("$", justify="right")

        passed = cost = latency = 0.0
        results = []
        for task in tasks:
            with console.status(f"{model} · {task.name}"):
                result = mod.run_task(model, task)
            results.append(result)
            passed += result.passed
            cost += result.cost_usd
            latency += result.latency_s
            detail = result.detail or ",".join(n for n, _ in result.calls) or "—"
            if result.error:
                detail = f"{detail} [red]{result.error[:40]}[/red]"
            table.add_row(
                task.name,
                task.tests,
                "[green]✓[/green]" if result.passed else "[red]✗[/red]",
                detail[:60],
                f"{result.latency_s:.1f}",
                f"{result.cost_usd:.5f}",
            )

        console.print(table)
        # A graded family's value is in *which* checks failed, and the table
        # column is too narrow for that.
        for result in results:
            for check in result.checks:
                if not check.ok:
                    console.print(
                        f"  [dim]{result.task}[/dim] [red]✗[/red] "
                        f"[dim]{check.category}[/dim] {check.name}"
                    )
        console.print()
        graded[model] = results
        summary.append((model, int(passed), len(tasks), latency, cost))

    board = Table(title="summary", title_style="bold", header_style="dim")
    board.add_column("model")
    board.add_column("passed", justify="right")
    board.add_column("total s", justify="right")
    board.add_column("total $", justify="right")
    for model, ok, total, latency, cost in sorted(summary, key=lambda r: (-r[1], r[4])):
        color = "green" if ok == total else "yellow" if ok >= total * 0.6 else "red"
        board.add_row(model, f"[{color}]{ok}/{total}[/{color}]", f"{latency:.1f}", f"{cost:.5f}")
    console.print(board)

    # "passed" is all-or-nothing per task; a graded family also reports how
    # much of each category it earned.
    if hasattr(mod, "score_report"):
        console.print()
        mod.score_report(console, graded)
    return 0


def cmd_face(args) -> int:
    # Imported lazily so `jarvis tools` etc. don't pay for the voice stack.
    from . import avatars
    from .face import server as face_server

    # Process-scoped, like --dangerously-skip-permissions: this window runs as
    # one avatar without touching the owner's saved choice, so opening a second
    # face is not a way to silently change the first. With no -a and no
    # JARVIS_AVATAR, that avatar is the built-in default — `jarvis face` is
    # `jarvis face -a jarvis`. Switching in the HUD still works and still
    # persists; it just does not decide how the *next* window boots.
    try:
        avatars.pin_for_window(getattr(args, "avatar", "") or "")
    except LookupError:
        console.print(
            f"[red]no avatar named {args.avatar!r}[/red] — "
            + ", ".join(a.slug for a in avatars.available())
        )
        return 1

    if getattr(args, "dangerously_skip_permissions", False):
        # The ONLY way into approve-everything mode, by design. It is a
        # process variable, so a restart is always back to ask + allowlist.
        permissions.set_mode("all")
        console.print(
            "[bold red]⚠ PERMISSIONS OFF — every dangerous tool runs without "
            "asking until this process exits.[/bold red]"
        )
    session = _pick_session(args, "face")
    console.print(f"session: {session.id} {session.title!r} ({session.turns} turn(s))")
    return face_server.main(args.page, session=session)


def cmd_auth(args) -> int:
    # Human-only by design: the consent flow is a CLI subcommand, never a
    # tool, so the agent cannot initiate or widen its own access.
    if args.service == "onshape":
        from . import onshape_auth

        return onshape_auth.connect(redo=args.redo)
    if args.service == "discord":
        from .tools import discord

        return discord.connect()
    if args.service == "discord-guild":
        # v2 B1: which server, its permissions, the Jarvis categories and
        # #ungrouped — human-only, so no agent picks where channels go.
        from .v2.discord import setup

        return setup.run()
    if args.service == "spotify":
        from . import spotify_auth

        # The positional doubles as the Spotify client id — PKCE needs no
        # secret, so there is no file to point at, just the public id.
        return spotify_auth.connect(args.client_json)
    from . import google_auth

    return google_auth.connect(args.client_json)


def cmd_voice_link(args) -> int:
    # Human-only: the existing command judge asks for every jarvis CLI verb.
    from . import voice_link_setup
    return voice_link_setup.setup()


def cmd_desktop(args) -> int:
    # Human-only, like `jarvis auth`: installing and starting the bridge is
    # how the owner hands over the desktop, so it is never a tool.
    if args.action == "setup":
        from . import desktop_setup

        return desktop_setup.setup()

    from .desktop import SESSION

    SESSION.start()
    if args.action == "status":
        if args.wait:
            console.print(f"Waiting up to {args.wait}s for the bridge to connect…")
            SESSION.wait_for_bridge(args.wait)
        console.print(SESSION.status())
        return 0 if SESSION.connected else 1
    return 0


def cmd_vex(args) -> int:
    # Human-only, like `jarvis desktop setup`: which VEX executables the HUD's
    # Build, Download and brain terminal run is the owner's choice, made here.
    # There is deliberately no `jarvis vex download`: sending code to a robot
    # is only ever the owner's click in the HUD (decision V-2).
    from .v2 import vex_setup

    return vex_setup.run()


def cmd_route(args) -> int:
    from .v2.router import cli
    return cli(args)


def cmd_hud(args) -> int:
    """Start the v2 service once, then open the owner's app-mode browser.

    `jarvis hud install` builds `hud/` and installs it where the daemon serves
    it from (decision C-1, ED-4): a human or lead step, never a tool. `jarvis
    hud rebuild` is the same install with `npm ci --ignore-scripts` first when it is needed,
    and optionally a pull before and a restart after (`v2/owner_ops.py`)."""
    import subprocess
    import time
    from .v2 import hud_install
    from .v2.daemon import is_running
    action = getattr(args, "action", "open")
    if action != "rebuild":
        stray = [flag for flag, name in (("--pull", "pull"), ("--restart", "restart"),
                                         ("--clean", "clean"), ("--force", "force"))
                 if getattr(args, name, None) not in (None, False)]
        if stray:
            console.print(f"[red]{', '.join(stray)} {'is' if len(stray) == 1 else 'are'} only "
                          f"for `jarvis hud rebuild`, not `jarvis hud {action}`.[/red]")
            return 2
    if action == "install":
        return hud_install.main(allow_dirty=bool(getattr(args, "allow_dirty", False)))
    if action == "rebuild":
        from .v2 import owner_ops
        return owner_ops.rebuild(pull_first=bool(getattr(args, "pull", False)),
                                 restart_after=bool(getattr(args, "restart", False)),
                                 clean=bool(getattr(args, "clean", False)),
                                 allow_dirty=bool(getattr(args, "allow_dirty", False)),
                                 force=bool(getattr(args, "force", False)),
                                 wait=_wait(args))
    if not config.HUD_DEV and hud_install.newest(config.HUD_DIR) is None:
        console.print("[yellow]No HUD is installed, so the window will say so. "
                      "Run `jarvis hud install` first.[/yellow]")
    from .v3 import switch
    env = switch.default_env()
    if switch.v3_active(env):
        result = switch.to_v2(env)
        if result:
            return result
    elif switch.v3_responds(env):
        env.out("The foreground v3 daemon is running. Stop it with Ctrl+C in its terminal, "
                "then run `jarvis hud` again.")
        return 1
    if not is_running(config.DAEMON_PORT):
        child = subprocess.Popen([sys.executable, "-m", "jarvis", "daemon2"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
        deadline = time.monotonic() + 15
        while not is_running(config.DAEMON_PORT):
            if child.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError("the v2 daemon could not start; run jarvis daemon2 for details")
            time.sleep(0.1)
    if not args.no_window:
        from .face.server import launch_window
        try:
            launch_window(f"http://localhost:{config.FACE_PORT}/")
        except ValueError as exc:
            console.print(f"[red]{exc}[/red] The daemon is running; open the HUD by hand.")
            return 2
    return 0


def _wait(args) -> float:
    from .v2 import owner_ops
    wait = getattr(args, "wait", None)
    return owner_ops.WAIT if wait is None else wait


def cmd_restart(args) -> int:
    """`jarvis restart`: restart the v2 daemon's systemd unit and report on
    it (`v2/owner_ops.py`). The owner's, from their own terminal — DENY for
    every agent."""
    from .v2 import owner_ops

    return owner_ops.restart(force=bool(getattr(args, "force", False)), wait=_wait(args),
                             handed_off=bool(getattr(args, "handed_off", False)))


def cmd_daemon2(args) -> int:
    if getattr(args, "action", "run") == "restart":
        return cmd_restart(args)
    stray = [flag for flag, name in (("--force", "force"),)
             if getattr(args, name, None) not in (None, False)]
    if stray:
        console.print(f"[red]{', '.join(stray)} {'is' if len(stray) == 1 else 'are'} only for "
                      "`jarvis daemon2 restart` (or `jarvis restart`).[/red]")
        return 2
    from .v2 import daemon

    return daemon.main()


def cmd_discord(args) -> int:
    from .v2.discord import commands

    return commands.main("sync" if args.sync else "check")


def cmd_skills(args) -> int:
    from .v2 import skills_link

    return skills_link.main(unlink=args.unlink, dry_run=args.dry_run)


def cmd_mcp(args) -> int:
    from .v2 import mcp

    return mcp.print_config() if args.action == "config" else mcp.main()


def cmd_daemon(args) -> int:
    from . import daemon

    if getattr(args, "action", "open") == "install":
        return daemon.install()
    return daemon.run()


def cmd_goal(args) -> int:
    from . import daemon, goals

    goal = goals.create(
        " ".join(args.statement),
        dollars=args.dollars,
        hours=args.hours,
        slices=args.slices,
    )
    console.print(f"goal [bold]{goal.id}[/bold] queued: {goal.statement}")
    console.print(
        f"caps: ${goal.budgets['dollars']:.2f} / {goal.budgets['hours']:g}h / "
        f"{goal.budgets['slices']} slices"
    )
    if not daemon.is_running():
        console.print(
            "[yellow]no daemon is running — the goal waits until "
            "`jarvis daemon` starts.[/yellow]"
        )
    return 0


def cmd_v4(args) -> int:
    from .v4.cli import main as v4_main

    return v4_main(args.words)


def cmd_goals(args) -> int:
    from . import goals

    found = goals.all_goals()
    if not found:
        console.print(f"[dim]no goals yet ({config.GOALS_DIR})[/dim]")
        return 0
    for goal in found:
        reason = f" ({goal.reason})" if goal.reason else ""
        console.print(
            f"{goal.id}  [bold]{goal.status}[/bold]{reason}  "
            f"{goal.slices} slices  ${goal.spent_usd:.2f}  {goal.statement[:80]}"
        )
    return 0


def cmd_sessions(args) -> int:
    found = sessions.recent(args.limit)
    if not found:
        console.print(f"[dim]no saved sessions yet ({config.SESSIONS_DIR})[/dim]")
        return 0
    table = Table(header_style="dim")
    table.add_column("id")
    table.add_column("title")
    table.add_column("where", style="dim")
    table.add_column("last", style="dim")
    table.add_column("turns", justify="right")
    table.add_column("$", justify="right")
    for item in found:
        table.add_row(
            item.id,
            item.title[:44],
            item.meta.get("surface", ""),
            sessions.when(item.meta.get("updated", 0)),
            str(item.turns),
            f"{float(item.meta.get('cost_usd', 0.0)):.4f}",
        )
    console.print(table)
    console.print(f"\n[dim]resume one: jarvis chat -r <id>   ·   {config.SESSIONS_DIR}[/dim]")
    return 0


def cmd_avatar(args) -> int:
    """List, switch, or scaffold an avatar (name + wake phrases + face)."""
    from . import avatar_templates, avatars, voice

    here = avatars.active()

    if args.action == "new":
        if not args.slug:
            console.print("[red]usage: jarvis avatar new <slug> [--template fox][/red]")
            return 1
        slug = args.slug.lower()
        if not avatars.SLUG_RE.match(slug):
            console.print(f"[red]{slug!r} is not a usable name (a-z 0-9 - _)[/red]")
            return 1
        template = args.template or "bust"
        if template not in avatar_templates.TEMPLATES:
            console.print(
                f"[red]no template {template!r}[/red] — "
                + ", ".join(sorted(avatar_templates.TEMPLATES))
            )
            return 1
        desc, accent, svg = avatar_templates.TEMPLATES[template]
        path = config.AVATARS_DIR / slug
        if path.exists():
            console.print(f"[red]{path} already exists[/red]")
            return 1
        path.mkdir(parents=True)
        name = args.name or slug.replace("-", " ").replace("_", " ").title()
        (path / "avatar.svg").write_text(svg, encoding="utf-8")
        (path / "avatar.json").write_text(
            json.dumps(
                {
                    "name": name,
                    "wake": [name.lower()],
                    "accent": accent,
                    "description": desc,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        console.print(f"created [bold]{path}[/bold] from the {template} template")
        console.print(
            f"[dim]edit avatar.svg / avatar.json, then: jarvis avatar {slug}[/dim]"
        )
        return 0

    if args.action:  # `jarvis avatar fox` — switch, persistently
        try:
            av = avatars.set_active(args.action)
        except LookupError as exc:
            console.print(f"[red]{exc}[/red]")
            return 1
        console.print(
            f"avatar is now [bold]{av.name}[/bold] "
            f"(wake: {', '.join(av.wake_labels())})"
        )
        console.print("[dim]a running face picks it up on its next window load[/dim]")
        return 0

    table = Table(header_style="dim")
    table.add_column("")
    table.add_column("slug")
    table.add_column("name")
    table.add_column("wake phrases")
    table.add_column("voice", style="dim")
    table.add_column("face", style="dim")
    for av in avatars.available():
        table.add_row(
            "→" if av.slug == here.slug else "",
            av.slug,
            av.name,
            ", ".join(av.wake_labels()).lower(),
            # What he will actually speak in, not what the file asks for — a
            # voice that is not installed falls back, and the list is where
            # the owner should be able to see that.
            voice.voice_for(av),
            "svg" if av.svg_path else "built-in",
        )
    console.print(table)
    console.print(f"\n[dim]{config.AVATARS_DIR}[/dim]")
    console.print(
        "[dim]switch: jarvis avatar <slug>   ·   "
        "new: jarvis avatar new <slug> --template "
        + "|".join(sorted(avatar_templates.TEMPLATES))
        + "[/dim]"
    )
    return 0


def cmd_voice(args) -> int:
    """List, clone, mix, audition, or remove local voices (human-only).

    Creation lives here and not in a tool on purpose — the `jarvis auth`
    reasoning: cloning a voice needs the speaker's lawful consent (the
    pocket-tts license says so explicitly), so making one is the owner's
    act, never the agent's. Using a voice that already exists is the cheap
    part and stays where it was: the HUD picker and avatar.json.
    """
    if args.action == "log":
        from .v3.cli import voice_log

        if args.rest or args.yes or args.days < 1 or args.limit < 1:
            console.print("Usage: jarvis voice log [--days N] [--limit N]")
            return 1
        return voice_log(args)
    if args.action in ("setup", "start", "stop", "status"):
        from .v3.cli import voice_helper

        if args.rest or args.yes:
            console.print(f"Usage: jarvis voice {args.action}")
            return 1
        return voice_helper(args)

    import os
    import shutil
    import subprocess
    import tempfile
    from pathlib import Path

    from . import pocket, voice

    action = args.action or "list"
    rest = list(args.rest or [])

    if action == "list":
        created = {
            v["name"]: v["created"]
            for v in (pocket.custom_voices() if pocket.available() else [])
        }
        table = Table(header_style="dim")
        table.add_column("voice")
        table.add_column("backend", style="dim")
        table.add_column("kind", style="dim")
        table.add_column("created", style="dim")
        for entry in voice.catalog():
            bare = entry["name"].removeprefix("pocket:")
            table.add_row(
                entry["name"],
                entry["backend"],
                entry["kind"],
                created.get(bare, "") if entry["backend"] == "pocket" else "",
            )
        console.print(table)
        if pocket.available():
            console.print(f"\n[dim]custom voices: {config.VOICES_DIR}[/dim]")
        else:
            console.print(
                "\n[dim]pocket-tts is not installed, so only Kokoro voices are "
                'listed — install with: uv pip install -e ".[pocketvoice]"[/dim]'
            )
        console.print(
            "[dim]clone: jarvis voice clone <name> <audio...>   ·   "
            "mix: jarvis voice mix <name> <voice>=<w> <voice>=<w>   ·   "
            "hear one: jarvis voice say <name> [text][/dim]"
        )
        return 0

    if action == "clone":
        if len(rest) < 2:
            console.print(
                "[red]usage: jarvis voice clone <name> <audio.wav> [more.wav ...][/red]"
            )
            return 1
        name = rest[0].lower().removeprefix("pocket:")
        sources = [Path(p).expanduser() for p in rest[1:]]
        if not args.yes:
            console.print(
                "Cloning a voice requires the speaker's lawful consent "
                "(pocket-tts license). Only clone a voice you have the right to use."
            )
            if input("Continue? [y/N] ").strip().lower() not in ("y", "yes"):
                console.print("aborted")
                return 1
        try:
            path = pocket.clone(name, sources)
        except Exception as exc:
            console.print(f"[red]{exc}[/red]")
            return 1
        console.print(f"cloned [bold]pocket:{name}[/bold] -> {path}")
        console.print(f"[dim]hear it: jarvis voice say {name}[/dim]")
        return 0

    if action == "mix":
        if len(rest) < 3:
            console.print(
                "[red]usage: jarvis voice mix <name> <voice>=<weight> "
                "<voice>=<weight> [...][/red]"
            )
            return 1
        name = rest[0].lower().removeprefix("pocket:")
        weights: dict[str, float] = {}
        for pair in rest[1:]:
            component, _, weight = pair.partition("=")
            component = component.strip().removeprefix("pocket:")
            try:
                weights[component] = float(weight)
            except ValueError:
                console.print(f"[red]{pair!r} is not <voice>=<weight>[/red]")
                return 1
        try:
            path = pocket.mix(name, weights)
        except Exception as exc:
            console.print(f"[red]{exc}[/red]")
            return 1
        console.print(f"mixed [bold]pocket:{name}[/bold] -> {path}")
        console.print(
            "[dim]hybrid blending is experimental — it interpolates the voice "
            "states. If it sounds wrong, clone from several files instead: "
            "jarvis voice clone <name> <a.wav> <b.wav>[/dim]"
        )
        console.print(f"[dim]hear it: jarvis voice say {name}[/dim]")
        return 0

    if action == "say":
        if not rest:
            console.print("[red]usage: jarvis voice say <name> [text...][/red]")
            return 1
        name = rest[0]
        text = " ".join(rest[1:]) or "Systems online. All diagnostics green."
        # A bare Kokoro name auditions as itself; everything else is pocket's.
        if name not in voice.available_voices():
            name = "pocket:" + name.removeprefix("pocket:")
        try:
            audio = voice.tts(text, voice=name)
        except Exception as exc:
            console.print(f"[red]{exc}[/red]")
            return 1
        suffix = ".wav" if audio.startswith(b"RIFF") else ".mp3"
        fd, out = tempfile.mkstemp(prefix="jarvis-voice-", suffix=suffix)
        with os.fdopen(fd, "wb") as fh:
            fh.write(audio)
        played = False
        if suffix == ".wav":  # paplay/aplay speak WAV; MP3 just gets a path
            for player in ("paplay", "aplay"):
                exe = shutil.which(player)
                if not exe:
                    continue
                try:
                    subprocess.run([exe, out], check=True, capture_output=True)
                    played = True
                    break
                except Exception:
                    continue
        console.print(f"[dim]{'played' if played else 'saved'}:[/dim] {out}")
        return 0

    if action == "rename":
        if len(rest) != 2:
            console.print("[red]usage: jarvis voice rename <old> <new>[/red]")
            return 1
        old = rest[0].lower().removeprefix("pocket:")
        new = rest[1].lower().removeprefix("pocket:")
        try:
            pocket.rename(old, new)
        except Exception as exc:
            console.print(f"[red]{exc}[/red]")
            return 1
        console.print(f"renamed pocket:{old} -> [bold]pocket:{new}[/bold]")
        console.print(
            "[dim]anything still pointing at the old name (an avatar.json, the "
            "HUD picker) falls back audibly — reselect the new name there[/dim]"
        )
        return 0

    if action == "rm":
        if len(rest) != 1:
            console.print("[red]usage: jarvis voice rm <name>[/red]")
            return 1
        try:
            pocket.remove(rest[0].lower().removeprefix("pocket:"))
        except Exception as exc:
            console.print(f"[red]{exc}[/red]")
            return 1
        console.print(f"removed pocket:{rest[0]}")
        console.print(
            "[dim]a running face keeps a removed voice cached until restart[/dim]"
        )
        return 0

    console.print(
        f"[red]unknown action {action!r}[/red] — list, clone, mix, say, rename, rm"
    )
    return 1


def cmd_tools(args) -> int:
    table = Table(header_style="dim")
    table.add_column("tool")
    table.add_column("args", style="dim")
    table.add_column("description")
    for name in sorted(tools.REGISTRY):
        entry = tools.REGISTRY[name]
        params = ", ".join(entry.schema["properties"])
        label = f"[yellow]{name}[/yellow]" if entry.dangerous else name
        table.add_row(label, params, entry.description.splitlines()[0])
    console.print(table)
    console.print("\n[dim]yellow = requires your approval before running[/dim]")
    return 0


def cmd_config(args) -> int:
    for tier, model in config.TIERS.items():
        console.print(f"{tier:14} {model}")
    console.print(f"\n[dim]memory: {config.MEMORY_DIR}[/dim]")
    return 0


def _seconds(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number of seconds") from None
    if not 0 < value <= 600:
        raise argparse.ArgumentTypeError("--wait takes 0 < SECONDS <= 600")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="jarvis", description="Your personal agent.")
    parser.add_argument("-v", "--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command")

    skills = sub.add_parser("skills", help="share skills with local CLIs")
    skills_sub = skills.add_subparsers(dest="action", required=True)
    link = skills_sub.add_parser("link", help="link repo skills into Claude Code and Codex")
    link.add_argument("--unlink", action="store_true", help="remove only links into this repo")
    link.add_argument("--dry-run", action="store_true", help="print the plan without changing files")
    link.set_defaults(func=cmd_skills)

    mcp = sub.add_parser("mcp", help="run the Jarvis MCP stdio server")
    mcp.add_argument("action", nargs="?", choices=["config"], help="print CLI registration snippets")
    mcp.set_defaults(func=cmd_mcp)

    chat = sub.add_parser("chat", help="interactive session (default)")
    chat.add_argument("-m", "--model", help="override the orchestrator model")
    chat.add_argument(
        "-c",
        "--continue",
        dest="continue_",
        action="store_true",
        help="continue the most recent session instead of starting a new one",
    )
    chat.add_argument("-r", "--resume", metavar="ID", help="resume a specific session id")
    chat.set_defaults(func=cmd_chat)

    ask = sub.add_parser("ask", help="run one prompt and exit")
    ask.add_argument("prompt", nargs="+")
    ask.add_argument("-m", "--model", help="override the orchestrator model")
    ask.set_defaults(func=cmd_ask)

    bench = sub.add_parser("bench", help="stress-test models on tool calling")
    bench.add_argument("models", nargs="*", help="OpenRouter model ids (default: cheap roster)")
    bench.add_argument("-t", "--task", action="append", help="run only these tasks")
    bench.add_argument(
        "--family",
        choices=["tools", "vocab", "agent", "cad"],
        default="tools",
        help=(
            "task family: canned tool-calling tasks, the real-browser vocab "
            "drill, agent-bench (whole-Jarvis, sandboxed, category-rated), or "
            "cad-bench (live Onshape — costs real API calls AND Onshape "
            "quota; builds and deletes cadbench-* assemblies in the sandbox)"
        ),
    )
    bench.set_defaults(func=cmd_bench)

    face = sub.add_parser("face", help="open the Jarvis HUD window (voice mode)")
    face.add_argument("page", nargs="?", default="jarvis.html", help="HUD page to open")
    face.add_argument(
        "-c",
        "--continue",
        dest="continue_",
        action="store_true",
        help="continue the most recent session instead of starting a new one",
    )
    face.add_argument("-r", "--resume", metavar="ID", help="resume a specific session id")
    face.add_argument(
        "-a",
        "--avatar",
        metavar="SLUG",
        help="run this window as a specific avatar (see `jarvis avatar`)",
    )
    face.add_argument(
        "--dangerously-skip-permissions",
        action="store_true",
        help="approve every dangerous tool without asking, until this process exits",
    )
    face.set_defaults(func=cmd_face)

    auth = sub.add_parser("auth", help="connect an external account (one-time, human-only)")
    auth.add_argument(
        "service",
        choices=["google", "onshape", "discord", "discord-guild", "spotify"],
        help="which service to connect",
    )
    auth.add_argument(
        "client_json",
        nargs="?",
        metavar="CREDENTIAL",
        help="google: path to the OAuth client JSON · spotify: the app's client id "
        "(omit either to show status and setup steps)",
    )
    auth.add_argument(
        "--redo",
        action="store_true",
        help="onshape only: redo the setup (keys, sandbox, libraries) even if connected",
    )
    auth.set_defaults(func=cmd_auth)

    voice_link = sub.add_parser("voice-link", help="pair the Windows voice agent (human-only)")
    voice_link.add_argument("action", choices=["setup"])
    voice_link.set_defaults(func=cmd_voice_link)

    desktop = sub.add_parser(
        "desktop", help="set up or check the Windows desktop bridge (human-only)")
    desktop.add_argument("action", choices=["setup", "status"], nargs="?", default="status")
    desktop.add_argument("--wait", type=float, default=0.0,
                         help="seconds to wait for the bridge to connect")
    desktop.set_defaults(func=cmd_desktop)

    vexcmd = sub.add_parser(
        "vex", help="find VS Code's VEX tools for the HUD's VEX view (human-only)")
    vexcmd.add_argument("action", choices=["setup"])
    vexcmd.set_defaults(func=cmd_vex)

    hud = sub.add_parser(
        "hud",
        help="open the v2 HUD (starts the daemon if needed), or `install`/`rebuild` it (human-only)",
        description=(
            "open     open the HUD window, starting the daemon if needed\n"
            "install  build hud/ and install it where the daemon serves it from\n"
            "rebuild  install with the latest changes: `npm ci --ignore-scripts` (no install\n"
            "         scripts run) first when node_modules is missing or older than\n"
            "         package-lock.json (or --clean), a fast-forward of main before\n"
            "         (--pull) and a daemon restart after (--restart) if asked, then\n"
            "         check the daemon serves the new build\n\n"
            "A HUD-only change needs only a reload of the window (Ctrl+R); restart the\n"
            "daemon only when Python changed."),
        epilog=(
            "rebuild exit codes: 0 installed and served; 1 refused or failed; 3 a turn is\n"
            "running or an approval waiting (or that could not be checked), so nothing was\n"
            "restarted; 4 installed but not verified (or the restart handed off).\n"
            "Owner-only: Jarvis is refused install and rebuild in every spelling."),
        formatter_class=argparse.RawDescriptionHelpFormatter)
    hud.add_argument("action", nargs="?", choices=["open", "install", "rebuild"], default="open",
                     help="install: build hud/ and install it; rebuild: npm ci --ignore-scripts when needed, "
                          "then install, then verify")
    hud.add_argument("--no-window", action="store_true", help="start the daemon without opening a browser")
    hud.add_argument("--allow-dirty", action="store_true",
                     help="install/rebuild: build even with uncommitted changes under hud/")
    hud.add_argument("--pull", action="store_true",
                     help="rebuild: first fast-forward main from origin/main (refused off main or "
                          "with uncommitted tracked changes; never stashes, resets or forces)")
    hud.add_argument("--restart", action="store_true",
                     help="rebuild: restart the daemon afterwards (as `jarvis restart`)")
    hud.add_argument("--clean", action="store_true",
                     help="rebuild: run `npm ci --ignore-scripts` even when node_modules looks current")
    hud.add_argument("--force", action="store_true",
                     help="rebuild --restart: restart even while a turn is running")
    # No option of `hud` (or `daemon2`) takes a value: the owner-op detector
    # reads `jarvis hud … rebuild` by its words, and a value before the action
    # (`--wait 30 rebuild`) would hide it. `jarvis restart --wait` has the
    # op as its first word. tests/v2/owner_ops_check.py pins this.
    hud.set_defaults(func=cmd_hud)

    restart_help = ("restart the v2 daemon (systemd's jarvis-daemon2) and report on it; "
                    "refused while a turn runs or an approval waits unless --force (human-only)")
    restart_epilog = ("Open HUD terminals end with the old daemon; press Ctrl+R in the HUD "
                      "afterwards. Exit codes: 0 restarted and answering; 1 refused or failed; "
                      "3 a turn is running or an approval waiting (or the daemon did not answer, "
                      "so that could not be checked), nothing restarted; 4 restarted but no new "
                      "daemon answered /status in time, or handed off from a HUD terminal. "
                      "Owner-only: Jarvis is refused it in every spelling.")
    restart = sub.add_parser("restart", help=restart_help, description=restart_help,
                             epilog=restart_epilog)
    restart.add_argument("--force", action="store_true",
                         help="restart even while a turn is running (it is cut off)")
    restart.add_argument("--wait", type=_seconds, default=None, metavar="SECONDS",
                         help="how long to wait for the new daemon to answer /status (default 30)")
    # Set only by the restart a HUD terminal hands to a transient unit outside
    # the daemon's cgroup (`owner_ops.hand_off`), so it never hands off again.
    restart.add_argument("--handed-off", action="store_true", help=argparse.SUPPRESS)
    restart.set_defaults(func=cmd_restart)

    daemon2 = sub.add_parser("daemon2", help="v2 daemon and local API; `daemon2 restart` = "
                                             "`jarvis restart`", epilog=restart_epilog)
    daemon2.add_argument("action", nargs="?", choices=["run", "restart"], default="run",
                         help="run: run the daemon in this process (systemd does this); "
                              "restart: as `jarvis restart`")
    daemon2.add_argument("--force", action="store_true",
                         help="restart: restart even while a turn is running")
    daemon2.set_defaults(func=cmd_daemon2)

    from .v3 import cli as v3_cli

    v3_cli.add_commands(sub, voice=False)

    v4 = sub.add_parser("v4", help="v4 warm voice agent: start, stop, status, say, timings, link", add_help=False)
    v4.add_argument("words", nargs=argparse.REMAINDER, help=argparse.SUPPRESS)
    v4.set_defaults(func=cmd_v4)

    discord = sub.add_parser("discord", help="v2 Discord surface (human-only)")
    discord_sub = discord.add_subparsers(dest="action", required=True)
    slash = discord_sub.add_parser("commands", help="check or register the slash commands")
    mode = slash.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true",
                      help="compare the registered commands with the code (default)")
    mode.add_argument("--sync", action="store_true",
                      help="register them with one bulk overwrite if they differ")
    slash.set_defaults(func=cmd_discord)

    route = sub.add_parser("route", help="show or configure v2 provider routing")
    route.add_argument("action", nargs="?", choices=["set", "models"])
    route.add_argument("role", nargs="?")
    route.add_argument("value", nargs="?", help="provider chain or provider for models")
    route.add_argument("model", nargs="?", help="model/effort for models")
    route.add_argument("--project", help="project routing table (set or view)")
    route.set_defaults(func=cmd_route)

    daemon = sub.add_parser(
        "daemon",
        help="headless always-on service: Discord gateway + DM approvals, no window",
    )
    daemon.add_argument("action", choices=["run", "install"], nargs="?", default="run")
    daemon.set_defaults(func=cmd_daemon)

    goal = sub.add_parser("goal", help="queue a background goal for the daemon")
    goal.add_argument("statement", nargs="+", help="what to accomplish")
    goal.add_argument("--dollars", type=float, default=None, help="spend ceiling")
    goal.add_argument("--hours", type=float, default=None, help="wall-clock ceiling")
    goal.add_argument("--slices", type=int, default=None, help="turn-slice ceiling")
    goal.set_defaults(func=cmd_goal)

    sub.add_parser("goals", help="list background goals").set_defaults(func=cmd_goals)

    saved = sub.add_parser("sessions", help="list saved conversations")
    saved.add_argument("-n", "--limit", type=int, default=20, help="how many to show")
    saved.set_defaults(func=cmd_sessions)

    avatar = sub.add_parser(
        "avatar", help="list, switch, or create an avatar (name + wake word + face)"
    )
    avatar.add_argument(
        "action", nargs="?", default="", help="a slug to switch to, or 'new'"
    )
    avatar.add_argument("slug", nargs="?", default="", help="slug for 'new'")
    avatar.add_argument("--template", help="starter art for 'new'")
    avatar.add_argument("--name", help="display name for 'new' (default: the slug)")
    avatar.set_defaults(func=cmd_avatar)

    voicecmd = sub.add_parser(
        "voice", help="local voices and the Windows voice helper (human-only)"
    )
    voicecmd.add_argument(
        "action", nargs="?", default="",
        help="list, clone, mix, say, rename, rm, setup, start, stop, status, or log"
    )
    voicecmd.add_argument("rest", nargs="*", help="arguments for the action")
    voicecmd.add_argument(
        "--yes", action="store_true", help="skip the consent confirmation (scripts)"
    )
    voicecmd.add_argument("--days", type=int, default=1, help="log: number of local days to read")
    voicecmd.add_argument("--limit", type=int, default=50, help="log: maximum number of records to show")
    voicecmd.set_defaults(func=cmd_voice)

    sub.add_parser("tools", help="list registered tools").set_defaults(func=cmd_tools)
    sub.add_parser("config", help="show configured model tiers").set_defaults(func=cmd_config)
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if not getattr(args, "func", None):
        args = parser.parse_args(["chat"])

    try:
        return args.func(args)
    except RuntimeError as exc:
        console.print(f"[red]{exc}[/red]")
        return 1


if __name__ == "__main__":
    sys.exit(main())
