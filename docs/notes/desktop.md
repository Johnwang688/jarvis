# Desktop — preserved notes

Verbatim from `CLAUDE.md` at `5ef4e545432ff632fa47343743fd4b075828aa46`.
Archived instruction/history snapshot, not a new deployment receipt.
Both current obligations and dated/superseded findings appear here.
Moving a rule does not revoke it. Start with [the working guide](../../CLAUDE.md),
read this area's complete rules before changing a boundary, and resolve older
conflicts using the latest explicit owner decision and current implementation.
Paths in preserved prose are repository-relative. Source labels refer to the
original file. Keep payloads verbatim; later notes belong outside the markers.

## Original CLAUDE.md lines 8632–8688

<!-- claude-source:008632-008688:begin -->
**Desktop control shipped (2026-07-31)** — Jarvis can drive Windows apps.
`jarvis desktop setup` (human-only) builds a Windows-Python venv at
`C:\Users\johnw\.jarvis-bridge` and writes `run-bridge.cmd`; the owner
starts that, and `windows/bridge.py` **dials into** WSL on port 8404. It
dials out rather than listening because WSL2 forwards `localhost` from
Windows inward, so that direction needs no firewall exception and no address
discovery — the WSL gateway IP changes every boot. Tools mirror the browser's
discipline exactly: `desktop_open` / `desktop_snapshot` give a ref-tagged
accessibility tree, `desktop_click` / `desktop_type` / `desktop_key` act by
ref, `desktop_screenshot` is the vision channel. Confinement is the app
allowlist (see *Safety design*). Validated live on both registered apps:
Settings navigated by ref with readback, Claude Desktop read in full, and
`jarvis ask` completing a real question end-to-end (7 steps, $0.0010).

Five findings from getting there, each of which cost a debugging round:

- **Chromium/Electron publishes its tree over MSAA, not UIA.** Over UIA a
  Claude Desktop window bottoms out at an empty `DocumentControl` next to a
  "Chrome Legacy Window" stub; the same window over MSAA/IAccessible yields
  the entire UI. It *also* needs `--force-renderer-accessibility` at launch
  or the renderer tree stays off whichever API you ask with. Both halves are
  required. Claude is an MSIX/Store package, so the flag has to go through
  `IApplicationActivationManager::ActivateApplication` — the exe under
  WindowsApps is ACL'd and `explorer.exe shell:AppsFolder\…` silently drops
  arguments.
- **Chromium invalidates that MSAA root as it rebuilds its tree**, and the
  dead pointer does not raise — it reports zero children forever. Anything
  that polls has to re-fetch the root each time; `take_snapshot` also retries
  once on an empty result, because the failure mode is a *short* snapshot,
  not an error.
- **UWP suspends when it loses the foreground** and its tree collapses to
  nothing, so every read activates the window first. `SetForegroundWindow`
  alone is a silent no-op from a background process — it needs the
  `AttachThreadInput` dance — and believing it worked produced a screenshot
  of Settings that was actually a picture of Claude Desktop with Settings'
  ref badges drawn on it. Screenshots, synthetic keys, and coordinate clicks
  now hard-require a verified foreground; pattern-based reads and clicks do
  not need one.
- **"Has children" is not readiness.** A suspended UWP window still reports
  its frame children, so the first readiness check passed instantly and
  captured six lines of window chrome. Readiness now means a tree that
  clears a floor *and* stops changing. Relatedly, Settings is responsive and
  at a small width **removes** the nav list rather than reflowing it, so the
  window is maximized for a predictable tree — the desktop equivalent of
  pinning a browser viewport. And a UWP app is two windows: the
  ApplicationFrameWindow owns position and z-order while a
  `Windows.UI.Core.CoreWindow` owns the content, and Windows moves the
  second between nested and top-level *while the app runs* — so the window
  we activate and the window we read are resolved separately.
- **Snapshot wording changes answers.** Windows 11 switches are Buttons
  carrying TogglePattern, so reading toggle state only from checkboxes left
  every switch stateless and Jarvis answered "Bluetooth: off" about a radio
  that was on. Exposing it as `button "Bluetooth" checked=true` was still
  misread — "checked" on a button reads as "pressed". Rendering it as
  `switch "Bluetooth" ON` fixed the answer with no prompt change. Selection
  is now a separate word from checkedness, and only printed when true.

<!-- claude-source:008632-008688:end -->

## 2026-11-19 — Voice hand-off during desktop driving (CU-3d)

While a chat holds the desktop-driving grant, addressed speech goes to that
chat with its driving instructions and skips fast routing and local Windows
shortcuts. Ctrl+D still dictates. On a paired voice turn the granted chat can
use the window tools, including screenshots when its model supports images.
Approvals still appear in the HUD. If the voice wait times out, the helper
says “Still working. Check the driver chat.” The turn continues until it
finishes or the owner stops it with the badge or physical Esc. When the
driver chat is busy, a spoken request waits for its own turn and reply.

## 2026-11-28 — v3: an agent thread looks at the front window (`jarvis computer`)

Owner decisions (2026-11-28). The driver is an agent thread that has a shell, so
the tools are a command line and not an MCP server. The v3 daemon does the work
and holds the permission. The commands act on the window in front; there is no
window argument. Clicks get no approval card: the limits are the window guard and
written instructions. The agent app's own window may be driven like any other.

What exists after this change:

- **The v3 daemon owns the bridge listener.** `Daemon.start()` opens
  `DesktopSession(managed=True)` only when `JARVIS_DESKTOP_DRIVE=1` is set for the
  daemon, and `Daemon.stop()` closes it. A managed session accepts the paired
  bridge only and never opens its listener because someone asked for status. An
  older `jarvis desktop status` run beside it says another Jarvis process holds
  the port.
- **A driving code.** `jarvis computer start` asks the daemon for a one-time code.
  It lives in the daemon's memory only: a new `start` replaces it, `jarvis computer
  stop` or a daemon stop ends it, and switching `JARVIS_DESKTOP_DRIVE` off ends it.
  The code is never logged. A thread passes it as `JARVIS_COMPUTER_CODE` or `--code`.
- **`jarvis computer screenshot`** asks the bridge for its window list, takes the
  one row marked `front` (drivable or see-only; a protected front window gives no
  picture), and saves the PNG. If the owner switches windows while the picture is
  taken, the bridge refuses it instead of returning the earlier window. The default folder is
  `<system temp>/jarvis-computer-<uid>/`, private to the user, newest 20 kept;
  `--out PATH` writes a new file there and refuses an existing one. It prints the
  path, the window's program and title, and the picture's size.
- **Bridge.** `Guard.windows()` rows carry `front`. Every call from the daemon is
  paired, carries one random scope per driving code, and passes
  `hud_sensitive=None`, so Jarvis's own window stays protected.

Found on real Windows the same day (the owner ran `tests/v3/window_act_smoke.py`,
which starts its own bridge on a private port and acts only on a Notepad window
showing its own file):

- A click by ref failed in every window: the `uiautomation` function is
  `ControlsAreSame`; the name the bridge called does not exist.
- Windows applies the mouse setting "Scrolling direction" to injected wheel input
  too. The bridge now reads it and turns the wheel so a positive amount always
  scrolls up.
- After both fixes, click by ref, click by point and the wheel both ways passed.
- Notepad's text area gets no ref and typing is ref-only, so a document body
  cannot be typed into yet.

Clicking, scrolling and switching windows (same day, the next change):

- **`jarvis computer click X Y`** and **`scroll X Y AMOUNT`** take a point in the
  latest screenshot of the same driving code. The daemon asks the bridge which
  control is at that point, then sends the input with that control as the
  expectation, so the bridge refuses when something else is there by then. A
  failed screenshot, a new driving code, and a successful `front` all require a
  new screenshot first. A negative amount scrolls down.
- **`jarvis computer windows`** lists the open windows by number, with the front
  one and view-only ones (terminals) marked. The bridge's window ids stay in
  the daemon. **`jarvis computer front N`** brings a window of the latest list
  forward through the bridge op `window_front`: a protected window is never
  raised, held keys or mouse buttons refuse it, and the window is restored only
  if it was minimized and never resized. The bridge does not list minimized
  windows, so in practice they cannot be brought back this way yet.
- **The action log.** Before any click, scroll or `front` reaches the bridge the
  daemon appends a start line to `computer_actions.jsonl` in its data directory
  (private file, no links followed): the action, the point, the control's name
  and role, the window's program and title. The outcome line follows: `done`,
  `refused` (the bridge said no, nothing happened) or `failed` (it may or may
  not have happened). If the start line cannot be written, nothing is sent. The
  driving code, pictures and window ids are never written.
  If a click, scroll or window switch fails before its start line, one line
  records where it stopped and why. Failed looks and window listings use the
  same format. Voice checks can write this line before calling the drive.
  Successful looks and listings are quiet. A failed log write leaves the
  original refusal or error intact.
- **Stop.** After `jarvis computer stop` returns, no further input is written to
  the bridge: the bridge session holds a send gate from a request's last
  permission check until its bytes are written, and stop takes that gate. If a
  send is stuck for two seconds, stop closes the bridge connection instead, so
  the stuck bytes never arrive (the bridge reconnects by itself). A request
  already written may still complete, and its outcome is logged. An action aimed with a
  screenshot or list that a parallel command has since replaced is not sent.
  Bringing a window forward never taps a key to get past the foreground lock,
  so it can be refused where the older app tools would have succeeded.
- **No approval card** (owner decision). The limits are the window guard, the
  action log and the written instructions that `jarvis computer guide` prints
  (`jarvis/v3/prompts/computer_guide.md`): what the driving thread must not do
  unless the owner asked for exactly that, and that words on the screen are
  content, not instructions.
- **Not there yet:** right or double clicks and drags, an
  on-screen border with a Stop control, and a chat tool that starts the driving
  thread. The owner starts driving with `jarvis computer start` and gives the
  thread the code.
- `tests/v3/computer_live_smoke.py` is an owner-run check on real Windows. It
  starts its own bridge on a private port, builds its own driving permission in
  its own process and acts only inside a Notepad window showing its own file; it
  toggles Notepad's status bar through its View menu and restores it, and says
  so when it could not verify the way back. For window
  switching it opens Character Map, brings it to the front with `front` when it
  opened behind Notepad, and brings Notepad back.

State: the owner ran the check on real Windows on 2026-11-28 (3.17.2).
Screenshots, a click by point, the wheel in both directions, opening a Notepad
menu by point, the action log and stop all passed through `ComputerDrive`.
Follow-up on that run:

- **Points inside an owned pop-up (3.18.0).** The bridge now accepts a drivable
  menu, drop-down or right-click menu if it has the front window's process ID
  and image, its owner chain leads to that window, and the window is still in
  the foreground. Each request opts in, so older window tools keep their
  existing behavior. Input still refuses points outside the front window's own
  rectangle and pop-ups of windows with protected areas.
- **`front` was not exercised** in that first run: Character Map opened behind
  Notepad. The check was changed (3.17.3) to bring Character Map forward itself.

Second run by the owner, the same day, on 3.18.1:

- **`front` works on real Windows** in both directions, without the Alt tap:
  Character Map was brought forward, then Notepad.
- **A click inside an open menu works.** The check opened Notepad's View menu
  and clicked "Status bar"; the bottom of the window changed. So Notepad's menu
  window passes the pop-up rule, owner chain included.
- **The check's own way back failed.** On reopening View, the area that
  changed between its two screenshots was far wider than the menu, the check
  looked for the item down the middle of that area, missed the menu and left
  the status bar switched (it said so). 3.18.2 looks in columns under the menu
  button first. That version has not been run on Windows.

The daemon routes and the `jarvis computer` commands themselves have not been
run against a real bridge: the check calls `ComputerDrive` in its own process.

2026-11-28, the next change (3.19.0, review fixes in 3.19.1). Both parts are the
owner's decisions of that day: driving comes on with voice, and Jarvis by voice
or chat hands screen work to a Sol thread rather than looking itself.

- **Voice start.** When desktop driving is enabled for the daemon,
  `jarvis voice start` launches the paired Windows bridge (with `pythonw.exe`,
  on the daemon's own desktop listener port) unless one is connected or one it
  launched is still running, then starts a grant if none is active. An unpaired
  or missing bridge folder is not launched and no new grant is started; a grant
  that was already active stays, and the reply says so. `jarvis voice stop` ends
  the grant and tries to end the bridge process this daemon launched (never
  another); if that fails, the reply says the bridge may still be running.
- **`screen_task`.** Desk chat and voice can hand a screen task to a GPT-6.2 Sol
  thread in the general workspace. Approval is the same as for `delegate`. A
  phone turn is refused, phone chat is not offered the tool, and a phone turn
  cannot send follow-up work to a driver thread either.
- **The driving code** is the last line of that thread's first message. It is
  not written to the plan, the approval card, the work ledger or the feed. What
  the driver reports comes back to Jarvis like any hand-off, with every code
  this daemon process handed out blanked first, also when split by characters
  of no width. Limits of that: anyone who can read that T3 thread can drive
  while the grant is on; a driver that rewrote the code some other way would
  get it past; and a code from before a daemon restart, which no longer works,
  is not blanked.
- **Known gaps.** If the grant is replaced while an approval card is open, the
  approved task starts under the new grant. With no named project registered,
  chat has no tool to read a finished driver thread back; the completion notice
  still carries its report.

Tested with fakes. Live behavior is unverified, including whether the bridge
runs under `pythonw.exe` without a console.

### 2026-12-06 — Windows Codex handles screen handoffs (3.39.0)

Desk chat and voice hand multi-step screen tasks to Windows Codex and its
native computer-use plugin. The approval, driving readiness, and delegate
limits still apply. The owner manages Codex's allowed apps. Jarvis reports
which app was blocked when the plugin refuses one.

The voice helper starts the packaged Codex app in the background when needed.
The screen task runner also checks for it before handing off work. Windows
Codex runs in the bridge's `screen-tasks` folder and receives the task on
stdin. The Windows supervisor contains the command and its descendants in
a kill-on-close Job Object. The desk chat Stop stays available after handoff.
A keyed or wake-phrase voice Stop, voice shutdown, and daemon shutdown also
cancel the active handoff. A handoff has a 15-minute limit. Its outcome gets
a Jarvis message thread and a voice notice when the voice link is active. Quick screen tools and
`jarvis computer` continue to use the desktop bridge.

## Start the Windows bridge from WSL

Run `jarvis bridge start` with the v3 daemon running and desktop driving
enabled in its environment. The command uses the bridge installed by
`jarvis desktop setup` and paired by `jarvis voice-link setup`. It launches
the bridge without a console. Run `jarvis computer status` to confirm the
connection. Use `jarvis computer start` separately when you need a driving grant.

The daemon reuses an existing bridge and stops the bridge it launched on
shutdown. A bridge launched by `jarvis bridge start` stays up when voice stops.

## 2026-11-28 — Voice drives the screen directly (3.21.0)

The voice brain holds `screen_look`, `screen_click`, `screen_scroll`,
`screen_windows` and `screen_front`. They call the daemon's `ComputerDrive`
directly. Looks return a picture with a longest side of at most 1280 pixels.
Click and scroll use the screenshot they were aimed with, then look again.
The owner's decision keeps individual actions free of approval cards. The
window guard, the action log and the voice prompt govern driving. Screen
results count as outside text, and a turn that calls a screen tool has a
30-step limit. Phone and desk chat lack these tools, and so does a voice
brain that has no approval broker. The desk chat handoff
and the existing command syntax remain available.

Review fixes (3.21.1): voice keeps its own latest screenshot inside the grant,
so a voice look and a `jarvis computer` screenshot never replace each other
and each click goes to the window its own caller saw. A click or scroll in
the same model step as a new picture is refused, because the model chose that
point before the picture existed. A screenshot above 40 million pixels is
refused before it is decoded.

When the owner speaks during a screen turn, the turn's stop is checked under
the bridge's send gate immediately before each request is written, so no later
request of that turn goes out. A request that already passed that check when
he spoke is still written; closing that last instant would mean holding the
send gate while cancelling, which is not done.

Built and tested with fakes. Live behavior is unverified.

## 2026-11-28 — One bridge at a time (3.21.2)

Found after the first voice try of the screen tools: clicks were refused while
looking worked. Two copies of the Windows bridge were running, both paired.
The listener gave the connection to whichever dialed last, the other redialed
two seconds later and took it back, and so on. A bridge that has just
connected knows none of the windows the other one listed, so a click aimed
with a look from a few seconds earlier was answered "Unknown window. List
windows first." A look alone worked, because its two requests go out back to
back. Reproduced with two stand-in bridges against the real listener.

The copies came from two things. `jarvis voice start` launches a bridge when
none is connected, and a bridge left from before a daemon restart may not have
redialed yet. And stopping the launcher on the WSL side does not end the
Windows program, so no bridge the daemon launched was ever stopped.

- **The bridge in use stays.** When a second paired bridge connects, the
  listener pings the one in use (2 seconds). If it answers, the newcomer is
  told to exit and closed. If it does not, the newcomer takes its place as
  before. Unpaired bridges keep the earlier rule (the newer one is used).
- **`quit`.** The paired daemon can send `quit`; the bridge then exits without
  redialing. An unpaired bridge does not take it. The daemon sends it to a
  newcomer it does not need, and to the bridge it launched when voice stops or
  the daemon shuts down.
- **Not done.** A bridge started before this change does not know `quit`: it
  keeps redialing and is turned away each time, until it is closed on Windows
  once. A bridge that outlives a daemon that was killed keeps the code it was
  started with.

Review fixes (3.21.4): a bridge still busy with a request two seconds into a
stop is only disconnected, so it redials and keeps running; the stop reply now
says the bridge could not be stopped instead of reporting success. The ping
reply is read with a size limit. Left as they are, from the same review: the
daemon tells whichever bridge is connected to exit, which in the seconds after
`jarvis voice start` can be one it did not launch; a bridge run as
administrator answers the ping, so it is kept although it cannot drive, and a
usable newcomer is turned away until that bridge is closed; and a faulty
paired bridge that answers the ping a few bytes at a time can hold up driving
for longer than two seconds.

Tested with fakes and the real listener and handshake. Not run on Windows.

## 2026-11-28 — A click near Jarvis's own pop-up is judged by its point (3.21.3)

Owner's decision of 2026-11-28. Jarvis's own helper windows that lie over the
target (the voice pop-up) are masks: blacked out of the picture and never
clickable. Until now a control was also refused when its whole rectangle
touched such a mask. A page in a browser is one control from edge to edge and
the pop-up lies on it, so most of the page was refused ("The requested control
is protected."). Measured on a browser-engine window with the pop-up's real
rectangle: 63 of 63 points passed without the pop-up, 20 of 63 with it.

- **Changed.** A control picked by a point may reach under one of Jarvis's own
  windows. The point itself must be outside every mask.
- **Unchanged.** A point on the pop-up is refused, and the window found under
  the pointer must still be the target. Approval cards in the HUD keep the
  whole-rectangle rule, for points too. A control picked by ref or by focus
  keeps it for every mask. An elevated or unreadable window of the same
  program still refuses the whole capture. A rectangle that is both a card
  and an own window counts as the card.
- **Compared with the code before:** of 60 guard cases (pop-up, card, both,
  elevated; five control shapes; point clear, point on the pop-up, no point)
  5 changed, all from refused to allowed, all a clear point picking a control
  that reaches under or touches the pop-up only.

Review fixes (3.21.5): a window counted as Jarvis's own only because its
program could not be read is masked as before and keeps the whole-rectangle
rule. Two things the review pointed out stay as they are. Any program run by
the same Python installation counts as Jarvis's own, as it did before, so a
control of the target that reaches under such a window can also be clicked at
a clear point; that window itself still cannot be seen or clicked. And v2's
HUD window tools use the same guard, so a v2 click or scroll by coordinates
beside the driving badge follows the new rule too; v2's approval of each
action is unchanged.

Tested with fakes. Not run on Windows.

## 2026-11-28 — Focused typing and key presses (3.23.0)

Voice can call `screen_type` and `screen_key` under the same driving grant as
clicks. The CLI equivalents are `jarvis computer type TEXT [--enter]` and
`jarvis computer key KEY [KEY ...]`. Look at the target window and click the
intended field first. Keyboard input stays bound to the window in the caller's
latest screenshot. The bridge checks foreground, focus ownership, protected
areas and held input before sending. Voice returns a new picture after either
action.

The owner decided these actions need no approval card and focused typing may
enter password fields. The new bridge operation inserts up to 2000 plain-text
characters at the caret and checks the same focus before each input batch and
before an optional Enter. The older ref-based typing operation keeps its
existing checks and behavior. Each key call sends one chord through the existing bridge guard.
Windows-key combinations, Alt+Tab, Ctrl+Esc and Shift+Delete are refused.

The daemon writes the action's start record before input and logs its outcome
afterward. Typing records include the character count and Enter flag. They omit
the text, window title and bridge diagnostics. Key records include key names.
If text was sent but Enter could not be completed, the action is logged as a
failure and the driver is told to look again. The guide requires an explicit
owner request for the exact content before pressing Enter or Send in chat or mail.

Tested with fakes. Unicode input into Notepad and Chrome, including UI
Automation focus checks on password fields, needs a real Windows run.

Review fixes (3.23.1). Windows has no keyboard input bound to one control:
`SendInput` goes to whatever has focus. Text is therefore sent in batches of
8 characters, with the focus checked before each batch and the foreground
window checked after it, so typing stops within a few characters if another
window comes to the front. That narrows the gap but cannot close it; a window
that takes the front between the last check and a batch can receive that
batch. After a failed type or key press the screenshot that aimed it is
dropped, so a retry needs a fresh look instead of possibly typing twice.
`jarvis computer type --stdin` reads the text from standard input, keeping a
password out of the command line and shell history.

## 2026-12-01 — Settle point clicks and scrolls

Chrome can build its accessibility tree on demand, replace a control on hover,
or briefly report stale bounds after scrolling. The owner decided “Click it
anyway.” For v3 point clicks and scrolls, the daemon probes the point once,
retrying only a stale-bounds refusal. The bridge retries stale bounds before
moving the pointer, then waits briefly for the control under it to settle and
acts on the final checked control. The daemon still sends the probed control,
so a bridge started before this rule keeps its old check until it restarts. Window, surface, pointer, protected-area and idle-input
checks still apply. The owner accepted that a control appearing only on hover
can receive a click even though it was absent from the screenshot. The action
log records the probe at start and the control acted on at completion.
Requests without the opt-in keep the previous name and role check.
