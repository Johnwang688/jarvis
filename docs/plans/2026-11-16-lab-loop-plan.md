# Lab loop: build variants, device slots, run capture and recording (plan, 2026-11-16)

**Status (2026-12-01): the owner approved this plan for implementation.**
Nothing is built yet. Read these points before the rest of the plan, because
the repository changed after it was written:

- **Retarget it at v3 first.** v2 has been frozen at `v2-final` since
  2026-11-23 and takes only security and bug fixes (AGENTS.md, "v2 is
  archived"). The plan below describes v2 code: `jarvis/v2/vex.py`, the v2
  HUD's VEX view, `terminal_read` and the v2 sub-agent rows. Before building a
  package, map it to v3 (`jarvis/v3/`, `hud3/`) or to the owner's `/vex:`
  Claude skills, and record that mapping in this file.
- **§9 is still open.** No question there has an owner answer yet. Ask the
  owner before building a package that depends on one; the bold defaults are
  proposals, not decisions.
- **LL-8 is mostly covered.** Since 2026-12-01 a worktree-cleanup skill with
  a weekly scheduled sweep does the inventory and safe removal. Build the
  Worktrees view only if the owner still wants it in the window.

**Status (2026-11-16): proposal, requested for implementation. Nothing is
built.** Written against `main` at `2925c0d3`. A Claude sub-agent wrote it
from a VEX-override lab session, at the owner's request: "describe the setup
we built today and turn it into Jarvis features, so every project gets it."
No owner decision is recorded yet. §9 lists the questions, with defaults in
bold. LL-0 (a probe) has to run before LL-1's design is settled.

Sections:
- §0: what the owner gets;
- §1: why, with the evidence;
- §2: the worked example (what VEX-override built on 2026-11-16);
- §3: what Jarvis already has;
- §4: boundaries this must keep;
- §5: the features, in priority order;
- §6: the per-project config;
- §7: work packages;
- §8: suggested project-side changes (not Jarvis work);
- §9: open questions;
- §10: assumptions and unverified claims;
- §11: not in scope.

## 0. What the owner gets

A **hardware lab loop** for any project that builds firmware for a device:

> edit → build variants → write them to the device's program slots → run on
> the device → read the device's log → summarise the run → record it

Today a chat drives each step by hand. Under this plan the HUD supplies the
wiring:

- **A Lab panel** for a project. It shows:
  - which variant is in which device slot, and from which build;
  - whether the owner's checkout has the build the chat says it has;
  - the last run and its summary.
- **Download all slots** with one click. The HUD retries a failed download,
  continues a batch from the slot that failed, and tells the owner when to
  move to a cable.
- **The device log is captured per run.** The HUD splits it at markers the
  project names, keeps each run, and (if the owner allows it) saves it to the
  project.
- **The chat is told when a run ends.** A cheaper recorder agent writes the
  run up in the background, so the next build is not held up.
- **A Lab mode for the chat:** one switch that sets the lab chat's model,
  effort and fast mode, and sets them back afterwards.
- **A worktree view:** every worktree of a project, marked merged, dirty or
  in use, with a cleanup button for the merged, clean ones.
- **Sub-agents stopped by a restart are shown as stopped by the restart.**
  One click asks the chat to start them again.

The VEX robot is the worked example throughout. The project supplies its own
scripts and data (variants, the log summariser, the record format). The HUD
supplies the UI, the device actions and the glue, from a small per-project
config.

## 1. Why

**Each turn of the lab loop took about 10 minutes on Opus** (owner,
2026-11-16), so the owner waited about 10 minutes between test runs. One
lab turn was:

1. Read the "vex brain" terminal (`terminal_read`).
2. Work out what happened from hundreds of raw `$LOG` lines.
3. Write the run up: the raw log, a `runs.csv` row, `session.md`, and a
   commit.
4. Edit the route.
5. Merge into the owner's `main` checkout and build.
6. Tell the owner which program to download and run.

Steps 2 and 3 came *before* the build, so the owner waited for the write-up
as well as the fix. Switching between variants of the same code also needed
a new edit and a new build each time.

On 2026-11-16 the session moved most of this into the firmware repo (§2).
That worked, but only for that repo, and it left these gaps:

| Gap | Evidence (2026-11-16) |
|---|---|
| Downloads fail partway | Through the V5 controller (radio, COM4), vexcom exits 4 at 50–60 % progress. The owner's usual path, the VS Code extension's Download, works. The brain's own USB port is worn, so a cable is not a dependable fallback. The lab's downloads run from WSL through `powershell.exe` (`build.ps1`, `tools/lab-slots.ps1`), with no retry. |
| The device-log terminal moves | The "vex brain" terminal gets a new id on every Connect. A download closes it (VX-UI-4a), so each run needs a new one. |
| Recording is manual | The chat copies the raw log, runs the summariser, writes the CSV row, session notes and commit, every run. The owner's standing rule is "record every run, without asking" (2026-11-01, repeated 2026-11-11). |
| Worktrees pile up | 24 VEX-override worktrees were removed by hand on 2026-11-16. Jarvis itself has 51 linked worktrees today (`git worktree list` at `2925c0d3`). Nothing tracks them. |
| Restarts orphan agents | When a session restart stops a background agent (route fixes, simulator retuning), the chat has to notice and start it again by hand. |

## 2. The worked example: VEX-override, 2026-11-16

All paths are in the VEX-override repo. The descriptions are summaries, so
read the files themselves before building against them.

- **Lab slots.** `lab-slots.json` lists up to 8 programs: `{slot, name,
  defines}`.
  - `name` has at most 10 characters (letters, digits, space, `._+-`). It is
    shown in the brain's program list.
  - `defines` are compile-time `LAB_*` switches. For example,
    `LAB_ROUTE=SkillsB3` overrides the route `main.cpp` selects, and
    `LAB_B3_LAST_STAGE=2` stops the route after stage 2.
  - `tools/lab-slots.ps1` builds every program from the current working tree
    and writes each one to its slot. Options: `-Only 2,4`, `-BuildOnly`,
    `-Rebuild`, `-Run N`, `-Port COMn`. The owner then switches variants with
    a tap on the brain, instead of waiting for an edit and a build.
  - It calls `build.ps1 download -Slot N -Name '<name>' -Define ... [-NoRun]`
    once per slot.
  - A build with defines goes to `build/slot<N>/`, which is cleaned when its
    define list changes. Variants differ only by defines; the source is the
    same.
- **Build stamp.** `tools/build-stamp.ps1` runs from the makefile on every
  build, including the VS Code Build button. It writes
  `build/gen/build-info.gen.h`, and `src/build-info.cpp` prints this line at
  startup and at the start of every route:

  ```
  $BUILD,<commit>[+<hash of uncommitted source edits>],<branch>,<local time>,<program name>,<defines>
  ```

  So every log names the exact build and slot that ran. `+xxxx` separates two
  hand-tuned builds of the same commit, and `dev` / `-` mark a plain build.
- **Run summariser.** `node tools/run-summary.mjs <log> [--row --runs
  <runs.csv>]` turns a run's serial log into one screen:
  - the build and slot;
  - how the route ended;
  - every HIT/MISS check;
  - each motion's time and error;
  - contact and sensor corrections, and grab times;
  - problems, and how many lines were garbled.

  `--row` adds a draft `runs.csv` row. The chat reads this output instead of
  the raw log.
- **Turn order.** The memory file `lab-run-workflow.md` sets it:
  1. Put buildable code into the owner's `main` checkout first: edit, merge,
     build, and say which slot holds what.
  2. Then hand the write-up (the raw log, the `runs.csv` row, `session.md`)
     to a background Haiku or Sonnet sub-agent.

  The same file says to record every run, to read the log with
  `terminal_read` by the title "vex brain" (because the id changes), and to
  save logs under `notebook/data/sessions/<date>/serial/HHMM.log`.
- **Practice around it:**
  - Each chat works in its own git worktree. It merges into `main` only
    after checking that `main` has no uncommitted edits in the merged files,
    because the owner hand-tunes values in `main` during the lab.
  - The owner uses `/fast` in lab sessions.
  - Background agents do long work (route fixes, simulator retuning) while
    the lab loop goes on.

Most of this is not VEX-specific. Any device project has variants, slots or
targets, a log, a run boundary, a summary and a record. §5 states each
feature in general terms first, then for VEX.

## 3. What Jarvis already has (this plan builds on it)

- **The VEX backend and view** (VX-1 to VX-UI-4b; `docs/notes/vex.md`,
  `jarvis/v2/vex.py`, `hud/src/state/vex.ts`):
  - Build, Rebuild, Clean and Download run as program terminals, with fixed
    argv tables and fingerprinted tools (`verify_tools`).
  - One device action runs at a time, and one build per project.
  - Download writes one slot per click. `slot` is 1–8, and `name` must match
    `DOWNLOAD_NAME`, `[A-Za-z0-9_][A-Za-z0-9_-]{0,19}`.
- **Download reliability work already done:**
  - When the last fresh USB reading is a controller alone, the download
    passes `--chan 1`, the radio's download channel (#285). Over the radio,
    that halved transfer time.
  - A download that exits 4 is retried by the same click's chain, up to 3
    tries with 3 s between them (`DOWNLOAD_TRIES`, `DOWNLOAD_RETRY_WAIT_MS`).
  - A USB check runs before every try (`settleUsb`, #344).
  - The download passes `--timer`.
  - The download is skipped when the binary is fresh (`GET /vex/fresh`).
  - Lab timings, 2026-10-29: about 5.5 KB/s over the radio with `--chan 1`
    (85,838 B in 15.5 s, plus about 2.4 s fixed), and about 173 KB/s over USB
    straight to the brain.
  - vexcom has no resumable or differential upload, and it already
    compresses (`2026-10-28-vex-gzip-uploader-decisions.md`).
- **The brain terminal**, `vexcom --quiet --user [COMn]`:
  - Its title is `vex brain`; its program is `vex-brain`.
  - It opens only on the owner's Connect, and a download closes it and never
    reopens it (VX-UI-4a).
  - Its output lives in a 1 MiB ring in the daemon. By design it never
    reaches the bus, a log or a file (`Leaks`; vex.md, VX-UI-4b).
- **`terminal_read(terminal, lines)`** (WP-F, `docs/hud-api.md`):
  - It resolves a terminal by id, title or panel number. Two terminals with
    the same title are an error ("names more than one terminal; use an id").
  - It returns at most 1000 lines and 48,000 characters, fenced as untrusted
    text and checked for credentials.
  - It runs only on the owner's desk turns. Sub-agents, task workers,
    schedules and relayed turns cannot call it.
- **Native sub-agents** (SV-1 to SV-4, `jarvis/v2/subagents.py`):
  - Each one is a live row in the chat and can be opened in a pane.
  - When the CLI that ran a child is gone (after a restart), the child is
    marked `stopped` with `stop_reason` GONE.
  - A model switch that reconnects the session also ends its children
    (`end_session`).
  - The child's brief is kept, and only the owner's transcript route serves
    it.
- **Thread model and effort:** `PATCH /threads/{id} {model?, effort?}`
  applies from the next message (2026-10-06 decisions).
- **Chat-to-chat relays:** `chat_send` and `chat_wait`, desk turns only.
- **Agent posts:** `owner_post` (agents post to the Inbox) and `schedules`
  (cron or interval tasks).
- **Worktrees:**
  - Tasks get a worktree under `<repo>/.jarvis/worktrees/` (design §7, with
    status from `worktrees.WorktreeStatus`: exists, branch, dirty, ahead,
    behind, last commit). Jarvis never deletes one with uncommitted changes
    unless the owner says so.
  - Codex chats get `config.CHAT_WORKTREES_DIR`.
  - Claude chats make their own worktrees wherever their instructions say.
    For VEX-override that is a sibling folder on `/mnt/c`, and for the Jarvis
    lead it is `~/.cache/jarvis-lead/wt/`.
- **Merge gate** (`merge_gate.py`): merging or closing a PR, or pushing to
  the default branch, always asks the owner. A local merge in the owner's
  checkout is not a push, so the gate does not see it.

## 4. Boundaries this must keep

These are earlier owner decisions. Where a feature here would change one, it
is listed in §9 as a question for the owner, and it is not assumed.

1. **A download is only the owner's explicit click** (V-2/V-3,
   `isExplicitClick`). No tool, MCP tool, CLI or Discord verb downloads, and
   any agent command naming `vexcom` is DENY. The lab loop today downloads
   through an agent-run `powershell.exe build.ps1 download`. That is the
   residual gap vex.md already names (a script that does not name vexcom on
   its line). LL-1 and LL-2 bring lab downloads back inside the owner's click.
   They do not add an agent download path.
2. **No run after download** (V-3, decision 1). `lab-slots.ps1 -Run N` and
   `build.ps1 download` (which passes `--run` unless `-NoRun`) start a
   program. The HUD's batch does not, and the owner starts the slot on the
   brain.
3. **No request names an executable, a path or an argument** for device
   actions. Variants reach the build as validated data (defines checked
   against a pattern), never as a script for the HUD to run. LL-2 keeps the
   build in `vex.py`'s fixed argv.
4. **Program output stays out of the bus, logs and files** (`Leaks`). LL-3's
   run capture keeps runs in daemon memory, the same as the ring. Saving a
   run into the project is a new owner decision (§9 Q3).
5. **`terminal_read` and anything like it runs on desk turns only.** A
   background recorder never reads a terminal. It works from a file the
   owner's desk turn or the owner's save produced.
6. **One device action at a time.** Each project's builds are serialised,
   and every card, crash and Stop rule of the download chain still applies to
   every slot of a batch.
7. **Jarvis never deletes a worktree with uncommitted changes** unless the
   owner says so (design §7). It never permanently deletes a project folder
   (CLAUDE.md, "Working on v2").

## 5. Features, in priority order

The priority is what would have saved the most lab time on 2026-11-16 (the
owner waiting between runs), weighed against how much each one costs.

### LL-1 (P0). Downloads that finish on a flaky link

**Problem.** A download that dies partway costs a full restart of that
download, and with `lab-slots.ps1` the rest of the batch fails with it. Today
(2026-11-16), downloads through the controller over radio (COM4) failed with
exit 4 at 50–60 %. A plain retry from zero dies at the same point. The VS
Code extension's download, which the owner normally uses, works. The brain's
USB port is worn, so a cable straight to the brain may drop mid-write too.

**What differs between the paths** (source reading, not yet measured):

| | VS Code extension | Jarvis HUD Download | `build.ps1 download` |
|---|---|---|---|
| `--chan 1` on a controller | yes (its default setting) | yes, on a fresh controller-only reading | **no** |
| Port | passed explicitly | vexcom picks it | passed explicitly (detected) |
| `--json` | yes | no | no |
| Retry on exit 4 | no | 3 tries, 3 s apart | no |
| Starts the program | not checked | never | yes, unless `-NoRun` |

On 2026-10-20 the owner saw exactly this failure without `--chan 1`: about
80 s per download and repeated exit 4. Adding the channel fixed it (vex.md,
"the radio's download channel"). **The likeliest cause of today's failures is
that the lab script does not pass `--chan 1`.** LL-0 checks that before
anything else is built.

**LL-0, a probe (the owner, about 15 minutes at the robot).** Download the
same binary over COM4 five times each way:

1. through the HUD's Download, which passes `--chan 1`;
2. through `build.ps1` with no channel (today's path);
3. through `build.ps1` with `--chan 1` added (a local edit in a scratch
   worktree);
4. through the VS Code extension.

Record the exit codes, the last progress and the `--timer` lines. If (1)
and (3) succeed where (2) fails, the fix in §8 (project-side) and LL-2
(downloads through the HUD) are most of the cure. Then LL-1 below narrows to
the batch and fallback parts.

**Proposed behaviour (HUD):**

1. **Lab downloads go through the HUD's download.** That path already has
   the channel, the retry and the USB settle, and it is the owner's click
   (LL-2 adds the batch).
2. **Retries that learn.** Each try records its link (controller or brain,
   with or without channel), its port, its last progress and its exit.
   - Exit 4 keeps the current 3-try rule.
   - A try that dies past 40 % twice in a row at about the same progress is
     reported as "the link drops at about N %", not as bad luck.
   - The status line names the pattern and suggests the next step (item 4).
3. **A batch continues from where it failed.** vexcom cannot resume a single
   upload: there is no option for it, and every transfer sends the whole
   program. So "resume" works per slot.
   - Slots that were written and confirmed are not sent again.
   - A batch stopped at slot 3 of 4 offers **Continue from slot 3**, which is
     a new owner click.
   - **Confirmed** means vexcom exited 0. Optionally, the HUD also checks
     `vexcom --programs` (an existing device read) after the batch, if its
     output names the slot (unverified: its real output shape is unseen,
     vex.md VX-1).
4. **Moving to a cable.** After the retries are spent on the radio, the
   status line offers:
   - "Connect the brain by USB, or tether the controller to the brain with a
     Smart Cable, then press Continue."

   The HUD already watches USB presence (brain `2888:0501`, controller
   `2888:0503`), so it can say when the new link appears. It never starts
   the next try by itself: Continue is a click. On a brain with a worn port
   the same retry rule applies, and the status says "USB link dropped" rather
   than "radio dropout".
   - Unmeasured: whether a tethered controller downloads at USB speed or
     radio speed, and whether it avoids the radio's dropouts. LL-0 can add
     this as a fifth row.
5. **No silent overwrite of the owner's slot.** A batch says, before the
   click, which slots it replaces, as the existing popover does for one slot.

**Project vs HUD.** The project supplies nothing new. The HUD changes
`state/vex.ts` (batch, per-slot state, Continue, cable prompt) and
`lib/vex.ts` (the pattern line). It changes `vex.py` only if LL-0 shows the
explicit port or `--json` matters.

**Acceptance (fakes, as every VEX check today):**

- The fake vexcom exits 4 at 55 % on its first two tries: the chain retries,
  the line names "drops at about 55 %", and the third try succeeds.
- In a 4-slot batch where slot 3 fails all tries, slots 1–2 are marked
  written and slot 4 is not sent. **Continue from slot 3** is offered, and
  pressing it sends slots 3 and 4 only.
- After the radio fails, a USB reading that changes to "brain present"
  changes the prompt to "Brain on USB. Continue?". Nothing is sent before the
  click.
- A card, a crash or Stop between slots drops the rest of the batch and says
  which slots are written, which are unknown and which were not sent.
- A mid-download Stop still marks that slot "may hold an incomplete program"
  (existing wording).
- No download starts a program.

### LL-2 (P0). Lab slots in the HUD: variants written to device slots

**Problem.** Switching variants needs an edit and a build. The project's
`lab-slots.ps1` fixes that, but it runs as an agent command outside the
HUD's download (§4 item 1), passes no `--chan 1`, starts a program, and stops
the whole batch on the first failure. The HUD's Download writes one slot per
click, under a name rule that refuses the lab's names (`B3 s1` has a space).

**Proposed behaviour.**

- **A Lab section in the VEX view** (or a "Lab" output tab), with a table of
  the project's variants:

  | Slot | Name | Defines | Built | In the slot | |
  |---|---|---|---|---|---|
  | 1 | B3 s1 | none | ✓ 14:02 `de685a0+3f1a` | ✓ 14:03 | Download |
  | 2 | B3 s2 | `LAB_ROUTE=SkillsB3 LAB_B3_LAST_STAGE=2` | ✓ | ✗ exit 4 at 55 % | Download |

- **Build all** builds every variant through the HUD's build, each in its own
  folder (`BUILD=build/slot<N>`), with its defines and program name passed as
  validated make variables.
- **Download all**, one explicit click, is one batch chain: clean or build as
  the freshness rule says, then each slot in order, with LL-1's retry and
  continue. A per-row Download sends one slot.
- **"In the slot"** is the HUD's record of what it last wrote (the build
  stamp's version and time, as the build printed it). It is a record of the
  HUD's own writes, not a device read: it says "unknown" after another tool
  writes the brain.
- **Agents never download.** An agent can edit the variants file (it is data)
  and run `vexbuild` to check that the variants compile. Only the owner's
  click writes the brain.

**Project vs HUD.**

- The **project supplies** the variants file (VEX-override's `lab-slots.json`
  as it is: `{slots: [{slot, name, defines}]}`) and the source switches the
  defines select (`#ifndef LAB_X`). It also supplies whatever makes the
  binary report its build, if it wants the "In the slot" column filled from
  the device log (the `$BUILD` line).
- The **HUD supplies** the table, the batch and the build with defines, all
  inside `vex.py`'s fixed argv:
  - `build_argv` gains `LAB_DEFINES="-DNAME[=value] …"`, each define
    checked against a strict pattern (VEX-override's own is
    `^[A-Za-z_][A-Za-z0-9_]*(=[A-Za-z0-9_.+-]+)?$`);
  - it gains `BUILD=build/slot<N>` and the program name as
    `LAB_PROGRAM_NAME`, with the define-list marker and the clean as
    `build.ps1` does them;
  - `_fresh` and the build digest take the defines into account (a binary
    built with other defines is never "fresh");
  - the per-variant folder is cleaned when its define list changes.
- Jarvis's program terminals empty `WSLENV`, so nothing reaches Windows
  `make.exe` through the environment. VEX-override's `build-stamp.ps1` reads
  `LAB_PROGRAM_NAME` and `LAB_DEFINES` from the environment of the make
  recipe. GNU make exports variables set on its command line to recipes, so
  passing them as make arguments should reach it. LL-2a's tests check this
  against a fake make, and the first real build checks the `$BUILD` line.
- How a define reaches the compiler is project-specific. VEX-override's
  makefile adds `LAB_DEFINES` to the compiler flags; the stock VEX template
  does not. The config says the variable name, and the HUD refuses defines
  for a project whose config does not declare one (§6).

**Name rule (owner decision, §9 Q2).** `DOWNLOAD_NAME` refuses spaces and
allows 20 characters. The brain shows about 10, and VEX-override's names have
spaces. The default is to widen the rule for lab names to
`[A-Za-z0-9 ._+-]{1,10}`, which `to_windows` must still accept as one argv
element.

**Acceptance (fakes):**

- A four-variant file builds four binaries in four folders. The fake make
  receives each define list, and a changed list cleans that folder first.
- A define with a quote, a space inside a value, `$(...)` or a non-ASCII
  character is refused before make runs.
- **Download all** sends four downloads with four names and slots, never
  passes `--run`, and is refused under a card.
- An agent's tool call or route cannot start a batch: the batch route
  answers only the owner's Origin, and the store's batch is reached only from
  the button's trusted click.
- "In the slot" reads "unknown" once a download fails or after a daemon
  restart.

### LL-3 (P0). The device log, pinned and split into runs

**Problem.** The chat reads the device log with `terminal_read("vex
brain")`. A download closes the brain terminal, and the next Connect makes a
new one. If an ended `vex brain` is still listed, the title names two
terminals and the read fails ("use an id"). This is a likely cause of the
"id changes" note, not yet confirmed. One read returns at most 1000 lines or
48,000 characters, and the ring holds many runs back to back. The chat then
has to find the latest run itself and copy it out by hand for the record.

**Proposed behaviour.**

- **A project device log.** The daemon treats the project's device-log
  terminal (VEX: the brain terminal) as one logical log that outlives each
  Connect. The text of every session is appended, in memory and capped (for
  example the last 8 MiB per project), so a download in between loses
  nothing.
- **Runs.** The project names a start marker and end markers as regular
  expressions. For VEX-override:
  - start: `^\$BUILD,`, which is printed at boot and at the start of every
    route;
  - end: `auton (route finished|disabled) at`.

  The daemon cuts the log into runs, each with a sequence number, start and
  end time, and the first start-marker line (which names the build). A run
  with no end marker by the next start, or after a quiet period, is
  "incomplete".
- **Reading a run.** A new desk-only tool, `device_run_read(project="",
  run="latest", lines=1000)`, returns one run's text with the same fence,
  credential guard and caps as `terminal_read`. `run` is `latest`, a number,
  or `previous`. It never needs a terminal id.
- **Run ended.** When a run ends, the HUD posts a short notice into the
  project's lab chat (the Lab panel says which chat that is):

  > Run 14 ended (B3 s2, `de685a0+3f1a`, 812 lines).

  It never carries the log's text, so it is safe for the bus. This is a new
  turn trigger, so it is §9 Q4; the default is to show the notice as a status
  row the owner can send with one click.
- **Saving a run** (owner decision, §9 Q3). Default: a **Save run** button
  in the Lab panel writes the run to a path the config names, with the date
  and time filled in. For VEX-override that is
  `notebook/data/sessions/{date}/serial/{HHMM}.log`. The owner can turn on
  "save every run" per project.

**Project vs HUD.** The project supplies the markers and the save path
pattern (§6). The firmware prints a marker at each run's start; VEX-override
already prints `$BUILD`. The HUD supplies the logical log, the split, the
tool, the notice and the save.

**Acceptance:**

- Three runs streamed through a fake `vexcom --user`, with a fake download
  (and so a new terminal) between run 2 and run 3, come back as runs 1–3 from
  `device_run_read`, each whole.
- With an ended brain terminal still listed, `device_run_read` still works.
- A run longer than 1000 lines reports how much was left out, and `lines`
  pages through it.
- The tool is refused off-desk (sub-agent, task, schedule, relay), with the
  same refusal as `terminal_read`.
- With "Jarvis can read" off for the brain terminal, every run from that
  terminal is refused.
- Nothing from a run's text reaches the bus, the daemon log or a file unless
  the owner saved it. The `Leaks` check is extended to the run store.

### LL-4 (P1). The run summary, at the end of a run

**Problem.** The chat used to read hundreds of raw lines. `run-summary.mjs`
cut that to one screen, but the chat still has to remember to run it, with
the right paths.

**Proposed behaviour.**

- When a run is saved (LL-3), the Lab panel offers **Summary**, which runs
  the project's summariser on the saved file and shows its output in the
  panel.
- The run-ended notice to the chat names the saved path and the summariser
  command, so the chat's turn starts from the summary.
- **Who runs the summariser.** It is project code that an agent can edit.
  The daemon running it by itself would be an ungated command. So the
  default is that the summariser runs:
  - as the owner's click in the panel (a program terminal, as Build is); or
  - as a command in the chat's own turn, through the normal gate (the
    owner's allowlist can admit `node tools/run-summary.mjs`).

  Running it automatically on every run end is §9 Q5.

**Project vs HUD.** The project supplies the summariser and its argv
template, for example `["node", "tools/run-summary.mjs", "{log}", "--row",
"--runs", "{runs_csv}"]`. The HUD supplies the trigger, the panel and the
notice.

**Acceptance:** a saved fake run whose summariser prints a fixed screen
shows that screen in the panel. A summariser that exits non-zero, hangs past
a timeout (for example 20 s) or prints more than a cap is shown as such and
never blocks the next run.

### LL-5 (P1). A background recorder on a cheaper model

**Problem.** The write-up (raw log, `runs.csv` row, `session.md`,
`changes.csv`, commit) took Opus time before every build. The turn-order fix
(hand it to a Haiku or Sonnet sub-agent) lives in one project's memory file,
and the chat has to remember it.

**Proposed behaviour.**

- The Lab panel names a **recorder**: a model, Haiku or Sonnet by default,
  and the project's record instructions, a file path from the config. For
  VEX-override that is `notebook/data/README.md` plus the memory file's
  rules.
- After a run is saved, the lab chat's next turn is prompted (by the
  lab-mode instructions in §5 LL-6) to start the recorder as a background
  sub-agent with the saved log, the summary and the session folder. The
  chat does not wait for it. It goes straight to the next build.
- The recorder never reads a terminal (§4 item 5). It works only from the
  saved file.
- The panel shows the recorder's state per run: recorded, recording, failed,
  or stopped by a restart (LL-9).

**Why a sub-agent and not a daemon job.** Sub-agents already have rows,
transcripts, Stop and accounting (SV-1 to SV-4). A daemon-run recorder would
need its own model plumbing and gate. The HUD's part is the config, the
prompt it gives the chat, and the per-run state. An alternative is a separate
"recorder" chat reached by `chat_send`, which survives the lab chat's
restarts; it is §9 Q6.

**Acceptance:** after a saved run, the chat's lab instructions name the
recorder model and the files. The recorder's row appears under the chat, and
the Lab panel shows "recorded" when it finishes, or "failed" with its last
result.

### LL-6 (P1). Lab mode for a chat: model, effort, fast mode and turn order

**Problem.** The owner switches to `/fast` for lab sessions and wants short
turns. The rules for a lab turn (build first, then record; use slots; read
the summary) live in project memory, and every new chat has to find them.

**Proposed behaviour.**

- A **Lab mode** switch on a chat, offered when the project has a lab config.
  Turning it on:
  - sets the chat's model and effort from the config (default: the thread's
    current model, effort `medium`) through the existing `PATCH
    /threads/{id}`, from the next message;
  - turns on the CLI's fast mode for the session, if Jarvis can (§10 A3);
  - adds the project's lab instructions to the chat (a skill, or the config's
    instructions file).
- Turning it off restores the model, effort and fast setting it saved.
- **A model switch reconnects the session, which stops running sub-agents**
  (`end_session`, "reconnected for a model switch"). So Lab mode does not
  switch while a sub-agent runs. It waits for them to finish, or asks the
  owner, and says which sub-agents would stop.
- The **lab instructions** (shipped as a Jarvis skill, `skills/lab-loop/`)
  say the turn order in general terms:
  1. Put buildable code where the owner builds from, and build it.
  2. Say which slot holds what.
  3. Only then start the recorder.
  4. Read runs with `device_run_read` and the summary, never the raw log.

**Acceptance:** with a sub-agent running, Lab mode's switch says which one
would stop and changes nothing until the owner confirms or it finishes. On
and off round-trips the thread's model and effort exactly, including
`model: null`.

### LL-7 (P1). Is the owner's checkout what the chat says it is?

**Problem.** The chat works in its own worktree. It merges into the owner's
`main` checkout, where the owner hand-tunes values, and builds there. Two
mistakes cost runs:

- merging over the owner's uncommitted edits;
- the owner running a binary that is not the one the chat described.

The firmware repo's build stamp solved the second by printing the build in
every log. The first is still a check the chat has to remember.

**Proposed behaviour (Lab panel, one row).**

- **Main checkout:** its branch and HEAD, and which files have uncommitted
  edits. Line-ending-only differences are hidden, as the project's stamp
  hides them (`--ignore-cr-at-eol`).
- **Last build:** the stamp the last build printed, if the project prints one
  (the config gives its pattern). The row says whether it is HEAD plus the
  edits now in the tree.
- **Before a merge into main**, the lab instructions have the chat run a
  check that lists files that are both changed by the branch and dirty in
  main. This check could be a small `jarvis` CLI verb, read-only and
  allowlistable. A non-empty list stops the merge and asks the owner.

**Project vs HUD.** The project supplies the build-stamp line (optional).
The HUD supplies the row and the read-only check.

**Acceptance:** a temp repo with a dirty file in main that the branch also
changes makes the check list it and exit non-zero. CRLF-only differences are
not listed.

### LL-8 (P2). Worktree inventory and cleanup

**Problem.** 24 VEX-override worktrees were cleaned by hand on 2026-11-16.
Jarvis's own repo has 51 linked worktrees today, in at least four places
(`.claude/worktrees/`, `~/.cache/jarvis-lead/wt/`, `~/.cache/…`, and
sibling folders). Nothing says which ones are merged, dirty or in use.

**Proposed behaviour.** A **Worktrees** view per project, from `git worktree
list --porcelain` in the project's repo. One row per worktree:

- its path and branch;
- **merged** (the branch's tip is in the default branch) or not;
- **dirty**: uncommitted changes, ignoring CRLF-only (§10 A5);
- ahead and behind;
- last commit age;
- **in use**: a running or recent thread's folder is inside it, or a
  terminal's folder is;
- who made it, where Jarvis knows (a task's journal; otherwise unknown);
- whether it is locked or prunable.

Actions, each an owner click:

- **Remove** a worktree that is merged, clean and not in use (`git worktree
  remove`, never `--force`);
- **Remove all merged and clean**, listing them first;
- **Prune** stale entries.

A dirty or unmerged worktree is never removed from here. The owner opens it
instead. A branch is deleted only when merged and only on a second explicit
choice. This extends `worktrees.py`'s `WorktreeStatus` to worktrees Jarvis
did not create.

**Acceptance (temp repos):**

- Five worktrees (merged and clean, merged and dirty, unmerged, locked, and
  one whose folder is gone) show the right marks.
- "Remove all merged and clean" removes exactly the first.
- A worktree that holds a running thread's folder is "in use" and not
  removable.
- No action ever passes `--force` or deletes an unmerged branch.

### LL-9 (P2). Sub-agents a restart stopped

**Problem.** A daemon restart (or a session restart) stops background
agents. Jarvis already marks them `stopped`, reason GONE, but the chat does
not notice. The owner, or the chat on a later turn, has to see it and start
them again by hand. That is hard when it is a long route fix or simulator
retune running beside the lab.

**Proposed behaviour.**

- A GONE child's row says **"Stopped by a restart"**, with **Ask the chat to
  resume**.
- One click sends the parent chat a message (a normal owner message) naming
  the child, its brief (which the owner's route already serves), its last
  result and its worktree, if one is known. The message asks the chat to
  check the worktree's state and start it again.
- After a restart, the Inbox gets one line per chat with GONE children, so
  they are not missed.
- Resuming without a click is §9 Q7. The default is a click, because a resume
  spends model time and the work may no longer be wanted.

**Acceptance:** a recorded child read back after a simulated restart shows
"Stopped by a restart". The click sends exactly one message to the parent,
with the brief from the owner route. A child that ended normally (done,
failed, or stopped by the owner) never offers it.

## 6. Per-project config

The owner sets what runs and where things are saved. The project can carry
the data an agent may edit.

- **In the repo, agent-editable data:**
  - the variants file (`lab-slots.json`);
  - the record instructions;
  - the summariser script.
- **Owner-set, in the project's record** (the ProjectStore, set from the
  Lab panel; never read from the repo):
  - the device kind;
  - the markers;
  - the save path pattern;
  - the summariser argv template;
  - the recorder model;
  - Lab mode's model and effort;
  - which chat is the lab chat.

An example for VEX-override, as the Lab panel would store it:

```json
{
  "lab": {
    "device": "vex-v5",
    "variants_file": "lab-slots.json",
    "define_variable": "LAB_DEFINES",
    "name_variable": "LAB_PROGRAM_NAME",
    "run_start": "^\\$BUILD,",
    "run_end": ["auton (route finished|disabled) at"],
    "build_stamp": "^\\$BUILD,([^,]*),([^,]*),([^,]*),([^,]*),(.*)$",
    "save_run_to": "notebook/data/sessions/{date}/serial/{HHMM}.log",
    "save_every_run": false,
    "summariser": ["node", "tools/run-summary.mjs", "{log}", "--row", "--runs", "notebook/data/sessions/{date}/runs.csv"],
    "recorder": {"model": "claude-haiku-5-5", "instructions": "notebook/data/README.md"},
    "lab_mode": {"model": null, "effort": "medium", "fast": true}
  }
}
```

**Generality.** `device` picks an adapter. `vex-v5` is the only one this plan
builds, since it reuses everything in §3. A second device kind (for example a
microcontroller flashed over a serial port) would need its own fixed argv
table and device reservation, as VEX has. It is not designed here. The run
markers, the save, the summariser, the recorder, Lab mode, the checkout row,
worktrees and resume do not depend on the device, and work for any project
that has a log terminal. For a non-VEX project the log terminal is a shell
or program terminal the owner picks in the panel.

## 7. Work packages

One PR each, in this order. Tiers follow `claude-workflows` (implement /
review).

| Package | What | Priority | Depends on | Tier |
|---|---|---|---|---|
| LL-0 | The owner's download probe (no code) | P0 | none | the owner |
| LL-1 | Retry pattern, per-slot continue, cable prompt | P0 | LL-0 | Opus / Opus |
| LL-2a | `vex.py`: defines, program name and per-slot build folders in the fixed argv, freshness with defines, lab name rule | P0 | Q2 | Opus / Opus |
| LL-2b | HUD Lab table, Build all, Download all (the batch chain) | P0 | LL-1, LL-2a | Sonnet / Opus |
| LL-3 | Project device log, run split, `device_run_read`, run-ended status row, Save run | P0 | Q3, Q4 | Opus / Opus |
| LL-4 | Summary in the panel; the summariser as a click | P1 | LL-3 | Sonnet / Sonnet |
| LL-6 | Lab mode switch, `skills/lab-loop/` | P1 | none | Sonnet / Opus |
| LL-5 | Recorder config and per-run state | P1 | LL-3, LL-6 | Sonnet / Sonnet |
| LL-7 | Checkout row and the read-only merge check | P1 | none | Sonnet / Sonnet |
| LL-8 | Worktrees view | P2 | none | Sonnet / Opus |
| LL-9 | "Stopped by a restart" and Ask the chat to resume | P2 | Q7 | Sonnet / Opus |

**Where the time goes on 2026-11-16, and what each package would save:**

- LL-0, LL-1 and LL-2: every failed download, and each batch the
  lab-slots script restarted.
- LL-3 and LL-4: the read and the hand copy each run.
- LL-5 and LL-6: the write-up before the build, which was most of a 10-minute
  turn.
- LL-7 to LL-9: occasional, but each miss costs a run or an evening.

Every package keeps the house rules:

- a worktree and a branch `claude/ll-N-…`;
- acceptance tests written before the code by someone other than the
  implementer;
- fakes only, no real vexcom or device;
- tests under the memory cap;
- notes in `docs/notes/vex.md` (or the right area note) and the contract in
  `docs/hud-api.md`;
- real hardware behaviour marked UNRUN until the owner runs it.

## 8. Suggested project-side changes (VEX-override; not Jarvis work)

These belong to the firmware repo and are listed so the owner can hand them
to that project's chat. This plan does not make them.

1. **`build.ps1`: pass `--chan 1` when the port is a controller**
   (`VID_2888&PID_0503&MI_01` in `Get-V5DownloadPort`), as the extension
   and the HUD do. Also consider `--timer`. This is the likeliest fix for
   today's exit 4 (LL-0 confirms it).
2. **`tools/lab-slots.ps1`: keep going after a failed slot**, retry exit 4
   (3 tries), and print which slots were written. Not needed once LL-2
   carries lab downloads.
3. **`lab-slots.ps1 -Run`** starts a program after a download, which the
   HUD will not do (V-3). Under LL-2 the owner starts the slot on the brain.

## 9. Open questions (defaults in bold)

1. **Lab downloads only through the HUD's click (LL-1, LL-2).** Should the
   lab chat stop running `build.ps1 download` / `lab-slots.ps1` from WSL
   once LL-2 lands? **Yes: agents build and check, the owner's click writes
   the brain.** Other answer: keep the script path for when the HUD is not
   open. That stays the known gap of §4 item 1.
2. **Lab program names.** **Widen the name rule for lab variants to 1–10
   characters of letters, digits, space and `._+-`**, the brain's visible
   length. Other answer: keep `DOWNLOAD_NAME`, and the project renames
   `B3 s1` to `B3_s1`.
3. **Saving runs to the project (LL-3).** Program output has never reached a
   file. **A Save run button, with "save every run" as a per-project
   switch, off by default.** Other answer: memory only, and the chat writes
   the file as today.
4. **The run-ended notice (LL-3).** **A status row in the lab chat that the
   owner sends with one click.** Other answer: posted as a turn
   automatically, which starts a model turn on every run end.
5. **Summariser automatically on save (LL-4).** It is agent-editable code.
   **No: a click, or the chat's own gated command.** Other answer: run it on
   every save as an input-disabled program terminal.
6. **Recorder as a sub-agent or a separate chat (LL-5).** **A native
   sub-agent of the lab chat**, which has rows, Stop and accounting today.
   Other answer: a standing "recorder" chat fed by `chat_send`, which
   survives the lab chat's restarts.
7. **Resume after a restart (LL-9).** **One click per chat.** Other answer:
   automatic, after a grace period.
8. **Where the lab config lives (§6).** **Owner-set in the project record;
   variants stay in the repo.** Other answer: all of it in a repo file such
   as `.jarvis/lab.json`, which is agent-editable. The fields that run
   things would then need a card on change.
9. **Batch overwrite warning (LL-1 item 5).** **Name every slot the batch
   replaces in the button's help and the popover.** Other answer: a
   confirmation card per batch.

## 10. Assumptions and unverified claims

- **A1.** Today's failing downloads went through `build.ps1` /
  `lab-slots.ps1` from WSL, as the brief says ("Brain downloads run from WSL
  through `powershell.exe`"). If they went through the HUD's Download (which
  already passes `--chan 1` and retries), LL-0's comparison matters more and
  §8 item 1 matters less.
- **A2.** The "vex brain" id problem comes from a new terminal per Connect,
  plus an ended one still listed under the same title. Not reproduced.
- **A3.** How `/fast` reaches a Claude chat in Jarvis today is not known.
  The provider sends slash commands as stream-json user messages, so far
  only `/compact` (`_command_prompt`). Whether a typed `/fast` toggles the
  CLI's fast mode through that path, or is sent as text, needs a probe
  before LL-6 promises a fast switch.
- **A4.** `vexcom --programs`' real output shape is unseen (vex.md VX-1:
  "the output shapes in `tests/v2/vex_fake/` are guesses"). LL-1's optional
  slot confirmation depends on it.
- **A5.** Treating CRLF-only differences as clean is right for VEX-override
  (about 250 files differ only in line endings). It may hide real changes in
  another project, so make it a per-project choice, defaulting to the
  project's stamp behaviour.
- **A6.** A tethered controller's download speed and dropout rate are
  unmeasured.
- **A7.** Whether a killed WSL-interop vexcom also ends `vexcom.exe` on the
  Windows side (H9) is still open. A batch that retries right after a
  timeout could hit a port still held. The existing USB settle and port
  error (exit 6) handling should cover it, but LL-1's tests should include a
  "port busy" try.

## 11. Not in scope

- A resumable or differential upload: vexcom has none, and the 2026-10-29
  note puts vexide-style patching at 1–2 weeks for a ~15 s saving.
- Starting a program from the HUD, or any run after download (V-3).
- Agent-triggered downloads of any kind.
- Adapters for devices other than VEX V5 (§6 says what one would need).
- Changing the firmware repo (§8 is advice for it).
- Notebook analysis and charts: the recorder writes the data, and analysis
  stays the project's own.
