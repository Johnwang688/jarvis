# Jarvis Voice 2.0

Design for `jarvis/v4`, 30 December 2026. It extends the [local v4 prototype](../notes/v4.md). It leaves
v3 and T3 Code alone. The [December plan](2026-12-15-jarvis-v4-plan.md) stays the baseline for comparison.

**Goal.** Talk through a problem, point at something on screen, send large work to T3 Code, and keep
talking while it runs. Jarvis knows which job a remark refers to, and brings the result without being asked.

## Decisions

These replace the first sketch, which had one warm manager do both desktop and planning work.

1. **Two separate agents.** The *desk* is a warm Claude session that uses the PC and takes every request
   first. The *manager* is another persistent session that owns T3 threads. Neither waits for the other.
2. **The manager is a setting.** It runs on Claude Code or on Codex, with a chosen model and effort, and can
   be switched while Jarvis runs.
3. **GPT-Live is the main voice**, through client delegation. The local speech engines are the fallback.
   Nothing falls back the other way: Jarvis never starts a paid service by itself.
4. **A pop-up and a HUD section**, both drawn from the same state, with the same shortcut.
5. **Screen awareness only while voice is on.** It reads the front window's app and title, nothing else.
   A picture is taken only when the desk needs one. Turning voice off stops it and clears what it knew.
6. **Everything is off at the start.** No microphone, no window reading and no connection to OpenAI until
   the owner turns voice on. Cloud voice also needs its own switch, which says what goes where.

## The parts

```text
 pop-up (Windows helper)      HUD (localhost page)      jarvis v4 (command line)
        │ audio, clicks             │ commands, state          │ unix socket
        ▼                           ▼                          ▼
 ┌─ voice ────────────┐   ┌──────────────── the v4 service ─────────────────┐
 │ GPT-Live, or       │──▶│ desk: two warm Claude seats ──▶ PC, one action  │
 │ local speech       │◀──│        │ hands over                 at a time    │
 └────────────────────┘   │        ▼                                         │
   window awareness ─────▶│ manager: Claude Code or Codex ──▶ T3 threads     │
   (voice on only)        │        ▲                              │          │
                          │        └── reports ◀── job book ◀── watcher      │
                          └──────────────────────────────────────────────────┘
```

| Part | File | Owns |
|---|---|---|
| State | `state.py` | One snapshot with a revision, in memory. The pop-up, HUD and models all read it |
| Desk | `desk.py`, `brain.py`, `hands.py` | Requests, two seats, the PC lane, approvals |
| Manager | `office.py`, `manager.py`, `codex.py` | Briefs, T3 threads, decisions after a job changes |
| Jobs | `jobs.py`, `threads.py` | The job record, its thread, its reports, and the watch |
| Voice | `voice/` | Listening, speech, interruption, spending |
| Awareness | `awareness.py` | The front window, for a few seconds |
| HUD | `web.py`, `hud/` | The page and its commands |

## A request

1. The owner speaks, types in the HUD, or uses `jarvis v4 say`. Each becomes a desk task with an id (`T4`).
2. The desk answers, uses the PC, or calls `hand_to_manager`. There is no separate classifier.
3. A second request does not stop the first. It gets the other seat. If both want the PC, the second one
   is told who has it, so the model can stop that task when the owner is correcting it. Two input actions
   never run together.
4. A handed-over request gets its own id (`M2`), and the desk is free at once. The manager writes the brief,
   starts the thread and answers with what it did. Its answer comes back as a report.
5. Reports go to the HUD at once, and are spoken at a pause.

With GPT-Live, the delegation event only says that something was delegated. Jarvis builds the request from
the words that came before it, waits briefly for a late last word, and never acts on half a sentence.

## Jobs

A job is written down before its thread is started: id, project, title, brief, what it waits for, state.
The file is private, holds no conversation, and drops the brief once the thread has it. Finished jobs leave it after a week.

States: `waiting` (for another job), `starting`, `running`, `needs-you`, `finished`, `failed`, `stopped`, `unknown`.

- **Lost start.** If the answer to a start is lost, the job is `unknown`. Jarvis looks for the thread by its
  title and time before anything is started again. It never starts it a second time by itself.
- **Repeated news.** A change counts once, by thread, run and transition. News about an old run is ignored.
- **Review after a change.** The manager can record a job that waits for another. When the first one ends,
  the manager reads the result and decides whether to start it. A finished turn is not a finished goal.
- **Restart or manager change.** Open jobs are read from the file and checked with T3 first. Nothing is launched again.
- **No manager.** If the chosen one can't run, news still arrives in plain words, and jobs can still be stopped.

### Polling and push

T3 has no supported way to push thread changes to another program. Jarvis makes one waiting call for all
jobs, `wait_for_threads`. The connector answers it as soon as it sees a change, but it looks by polling, about
every 10 seconds for busy projects and up to 60 for quiet ones. So Jarvis reacts within a second of the
connector noticing, and the connector can take up to that long to notice. No model polls.

### Stopping a job

The connector has no tool that interrupts a thread. Until it has one (`stop_thread` is used if it appears),
stopping a job sends the thread a message to stop and shows **Stop asked** until T3 says it ended. Steering uses
the same call. The connector says whether the message reached the running turn or waits for the next.

Stopping speech, stopping a desktop task and stopping a job are three different things. Interrupting Jarvis
while he talks stops only the talking.

## Voice

**Cloud.** GPT-Live over a WebSocket from the service, 16 kHz both ways, `store: false`. The key is asked for in a
terminal, kept in a private file and never shown. A custom voice is made from a written description of its sound,
never of a named person. The connection closes after 30 quiet seconds and comes back with the talk key or an
answer he waits for. [The notes](../notes/v4.md#gpt-live) have the rules. When a connection is lost, the next one gets the conversation as text and the jobs as
they are now. Speech is cut on the PC at once, before the model knows.

**Spending.** Audio time is counted per day. At the daily limit, cloud voice stops and says so. The local voice
takes over if it is installed.

**Local.** The v3 speech engines, with the desk as the one that answers. Speech stays on the PC. The desk and
manager are still cloud models, and the HUD says so.

**What goes where**

| | Cloud voice | Local voice |
|---|---|---|
| Microphone audio while he holds the talk key | OpenAI | stays here |
| The words said to that voice | OpenAI and Anthropic | Anthropic, and OpenAI with a Codex manager |
| Jarvis's answers and reports | OpenAI and Anthropic | Anthropic, and OpenAI with a Codex manager |
| Tasks and threads: titles, states, questions | OpenAI and Anthropic | Anthropic, and OpenAI with a Codex manager |
| Front app and title, with a request | Anthropic, and OpenAI with a Codex manager | the same |
| A picture, when the desk takes one | Anthropic | Anthropic |

## Approvals

Nothing here can approve anything. A held action shows its summary and the link to the page that decides it. The
pop-up and the HUD can open that page, or withdraw the request. Voice, a manager, a worker and a typed message
cannot approve. The existing connector checks stay as they are.

## State

`state.py` holds one snapshot. Its sections:

| Section | Fields |
|---|---|
| `voice` | `on`, `engine` (`cloud`, `local`), `state` (`off`, `starting`, `ready`, `listening`, `working`, `speaking`, `error`), `micMuted`, `speakerMuted`, `note`, `helper`, `secondsSession`, `usdSession`, `secondsToday`, `usdToday`, `usdLimit` |
| `desktop` | `watching`, and while it is true `app`, `title`, `project`, `at` |
| `transcript` | `id`, `who` (`you`, `jarvis`), `text`, `final`, `via`, `at`. The last 60 lines |
| `tasks` | `id`, `kind` (`desk`, `manager`), `text`, `state` (`waiting`, `working`, `approval`, `done`, `failed`, `stopped`), `step`, `at` |
| `jobs` | `id`, `title`, `project`, `state`, `after`, `link`, `last`, `question`, `stopAsked`, `at` |
| `approvals` | `id`, `task`, `summary`, `link`, `expiresAt` |
| `reports` | `id`, `job`, `kind`, `text`, `heard`, `at` |
| `manager` | `provider`, `model`, `effort`, `state` (`ready`, `busy`, `starting`, `down`), `note`, `choices` |
| `settings` | `voiceEngine`, `cloudAllowed`, `keySet`, `voice`, `voiceId`, `voiceDescription`, `usdLimit`, `idleSeconds`, `maxMinutes`, `openMic`, `talkKey`, `localReady` |

## The HUD

One small page with no build step, in the look of the existing Jarvis HUD. It is served on this computer
only and needs a key that changes each time v4 starts. `jarvis v4 hud` opens it. Double-tapping Right Ctrl opens it
too while voice is on. Holding Right Ctrl talks.

## Checks before it is trusted

1. Two jobs at once with a question, repeated news, news from an old run, and a lost start: one correct update each, no
   second launch. Again with the manager down.
2. Interruptions, corrections, a delegation without words, speech during a report, and a dropped connection.
3. With voice off: zero window reads, zero sockets to OpenAI, zero helper processes.
4. On the owner's PC: the microphone, the pop-up, the custom voice and real desktop control.

Targets, not measurements: speech cut within 100 ms, and news on the HUD within 500 ms of the connector's answer.
