# Jarvis as engineering manager — scope and design (draft, 2026-12-06)

Status: **draft for the owner's review.** Nothing here is built yet.

## 1. What the owner wants

The owner talks to Jarvis like a product manager talks to an engineering lead:
by voice, describing what to build, without writing prompts. Jarvis does not
have to answer right away. He thinks it through, then says what he is starting.
The owner redirects or says "keep going". Jarvis starts work without asking and
asks only when he is genuinely unsure. All building follows `/claude-workflows`.
Jarvis manages **many engineering teams at once** (T3 threads, each running its
own `/claude-workflows` pipeline). He is the only one who talks to the owner,
and he passes on what the teams need.

Today's workflow, and the five problems it has:

| # | Problem | Fixed by |
|---|---|---|
| P1 | Typing is slower than speaking | Voice intake (§4.1), turn-taking (VT-2) |
| P2 | Switching between ~5 threads is tiring | Manager board + standup (§4.2, §4.3) |
| P3 | Reports scroll away unread under later sub-agent output | Unheard queue (§4.4) |
| P4 | Finished UI isn't put in front of the owner; feedback means alt-tabbing | Review session (§4.6) |
| P5 | Built UI isn't run through `/audit-ui` | Done 2026-12-06 in `/claude-workflows` §5 (UI PRs only) |

## 2. Owner decisions recorded (2026-12-06)

- **D1. No card for `work_start` or `work_send`**, including threads Jarvis
  starts on his own initiative. **After starting or messaging a thread, Jarvis
  tells the owner what he started** (spoken if voice is live, otherwise a
  message). That moves `thread.start` and `thread.send` to L1 ("do + tell")
  in all cases.
- **D2. `/audit-ui` runs in `/claude-workflows` only for PRs that touch UI.**
  P0–P2 are fixed automatically; P3 and redesign ideas are reported as Open.
- **D3. Scope and design doc first** (this file), then build in packages.
- **D4. Summarise, then start.** When a scope doc is ready Jarvis summarises it
  out loud, says "starting unless you stop me", and starts the build threads
  without waiting for a yes.
- **D5. Scoping threads run on Opus 5.5, high effort, fast mode**, unless the
  owner names Fable 5.2 or another model. Scoping is light, so fast mode is
  worth it.
- **D6. The standup runs automatically every time voice starts** after a break.

Risk, named once (D1): with no card, a thread brief written after Jarvis read
outside text (mail, a web page) goes to an engineering agent unseen. The
"tell after" message is where the owner would notice it. Merging still asks
(`pr.merge` stays L2), so nothing lands on `main` without the owner.

## 3. What already exists (v3, 3.35.1)

- Voice end to end (`jarvis/v3/voice/`), with a Claude session as the voice
  brain that holds the work tools. Live acceptance by the owner is pending.
- Work registry + ledger of Jarvis-started T3 threads (`work.py`), tools
  `work_projects`, `work_threads`, `work_show`, `work_start`, `work_send`.
- `work_watch.Watcher` sees threads settle and posts a message or feed brief
  with an excerpt of the final report.
- `t3_client.T3`: start, send, show (last N messages), list, wait. It can see
  a thread's **pending request count** but cannot read or answer the request.
- Messages as T3 threads (`messages.py`), the feed, the planner/executor for
  proposals.
- Screen tools (screenshot, click, windows, front) and Jarvis's own browser
  service (visible Windows Chrome window).

## 4. Design

### 4.1 Intake: talk, then think, then report back

A conversation about new work is **not** answered at once with a thread.

1. The owner talks. Turn-taking must allow long monologues with pauses
   (VT-2 end-of-command detection; VT-1 is PR #530).
2. Jarvis acknowledges briefly ("Got it, give me a minute on this").
3. Jarvis starts a **scoping thread** (D5: Opus 5.5, high effort, fast mode,
   unless the owner names Fable 5.2 or another model) whose job is the scope + design doc, following the project's
   plan → review → PR flow. Jarvis may answer simple questions about the
   repository himself first.
4. When the doc is ready, Jarvis summarises it out loud: what will be built,
   the open decisions, and which teams he'll start. Clear decisions go to the
   owner one at a time. If nothing is blocking, Jarvis says "starting unless you
   stop me" and starts the build threads straight away, without waiting for a
   yes (D1, D4). Each start is announced.

Jarvis asks for clarification only when the scoping thread or he himself
can't settle something from the request, the code or sensible defaults.

### 4.2 Manager board (new: `jarvis/v3/manager.py`)

One record per **initiative** (a piece of work the owner described), stored
next to the work ledger, private (0600/0700) like it:

- title, project, the owner's own words (transcript excerpt), created at
- scope doc path and PR, once written
- threads: id, role (scope / build / review / fix), status category
- `needs_owner`: a list of open questions or decisions, each with its source
  thread
- `last_report`: the latest final report per thread (§4.4)
- state: scoping → building → in review → waiting on owner → merged / dropped

The watcher already gets every status change. It updates the board instead of
(or as well as) posting a brief. The board has no new authority: it records
and summarises. Thread text stays untrusted data.

Tools for the voice brain and chat: `initiatives` (list), `initiative_show`,
`initiative_note` (record an owner decision), plus the existing `work_*`.

### 4.3 Standup on request

"Where's everything at?" gives a spoken rollup ordered by what needs the owner:
first decisions waiting on him, then work ready for review, then work still
running (one line each), then anything stuck. Detail on request ("tell me more
about the editor one"). D6: the rollup runs **every time voice starts** after a
break, without being asked.

### 4.4 Unheard queue (fixes P3)

- When a thread settles, the watcher takes its **final report**, not "the last
  message": by convention the PR body, or the last assistant message that
  follows the `/claude-workflows` report format.
- Each report enters an **unheard** list in the board until the owner has
  heard it (Jarvis read it aloud and the owner moved on) or said "skip".
  Sub-agent chatter never enters it.
- The standup always says "N reports you haven't heard". Nothing disappears
  by scrolling.
- `/claude-workflows` gets one rule: the final report goes in the PR body (or a
  fixed file in the worktree for non-PR work), so the source of truth is never
  chat scroll.

### 4.5 Questions from the teams

A thread waiting on the owner today only shows as `waiting` with a pending
request count. Needed:

- `t3_client` support to **read** a pending request (question + options) and
  **answer** it. Check what the T3 CLI exposes first; if it can't answer,
  Jarvis replies with `work_send` and the thread is told (in its brief) to ask
  in plain text instead of a blocking request tool.
- Jarvis answers what he can from the scope doc and earlier owner decisions,
  and passes the rest to the owner one at a time, saying which team is asking
  and why. The owner's answer is recorded on the board (`initiative_note`) so
  it is never asked twice.

### 4.6 Review session (fixes P4)

When a UI PR reaches "ready for review":

1. The build thread's report names the **preview URL** (a required field in
   `/claude-workflows` reports for UI PRs) and the routes it changed.
2. Jarvis opens that URL in his own browser window on the owner's screen
   (browser service). This is the owner-confirmed address case, not page-supplied.
   The preview port rules for Jarvis's browser need checking in this package.
3. Jarvis says "the settings page is up, take a look". The owner talks while
   looking. For each piece of feedback Jarvis takes a screenshot plus the
   pointer position at the time of speaking, so "make this bigger" can be
   resolved to a place on the page.
4. When the owner is done, Jarvis sends the feedback with the screenshots to
   the build thread as one `work_send`, and says what he sent. "Looks good,
   merge it" leads to the merge, which still asks (`pr.merge`, L2).

### 4.7 Many teams at once

There is no hard cap in the design. The practical limits are subscription usage
and this machine's memory (the agent memory caps: about five heavy agents at
once). The board keeps a **queue**: initiatives beyond the limit wait in
"scoping done, queued to build" and Jarvis says so. The limit is a setting, so
the v4 cloud machine can raise it.

## 5. Work packages

Each package is its own PR, built with `/claude-workflows`.

| ID | Package | Depends on | Notes |
|---|---|---|---|
| EM-0 | D1: `thread.start`/`thread.send` → L1 in every case, including after outside text; announce every start/send (voice if live, else message) | — | Policy change the owner made; before/after verdict diff required |
| EM-1 | Manager board store + watcher wiring + read tools | — | No new authority |
| EM-2 | Unheard queue + final-report extraction + `/claude-workflows` report rule | EM-1 | |
| EM-3 | Standup rollup (voice + chat) | EM-1, EM-2 | |
| EM-4 | Read and answer pending thread requests (`t3_client`), relay to owner, record answers | EM-1 | First: check what the T3 CLI supports |
| EM-5 | Intake flow: acknowledge → scoping thread → spoken summary → build threads | EM-0, EM-1 | Mostly voice-brain prompt + one tool |
| EM-6 | Review session: open preview, capture feedback with screenshot + pointer, send to thread | EM-1 | Check browser port rules |
| EM-7 | Concurrency queue + limit setting | EM-1 | |

Already planned elsewhere: VT-1 (#530) and VT-2 (turn-taking), and the owner's
live voice acceptance. **The voice sign-off comes first**: every package here
assumes voice works.

Suggested order: voice sign-off → EM-0, EM-1 in parallel → EM-2, EM-4 →
EM-3, EM-5 → EM-6 → EM-7.

## 6. Not in scope

- Replacing T3 as the place the teams run, or replacing `/claude-workflows`.
- Jarvis merging without the owner (`pr.merge` stays L2).
- Cloud execution (v4 design).

## 7. Open questions for the owner

None right now. The draft's three questions were answered as D4–D6.
