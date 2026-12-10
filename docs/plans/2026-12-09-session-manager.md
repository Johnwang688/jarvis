# Dev sessions: one rolled-up brief and a memory gate on thread starts (SM-1)

Owner request, 2026-12-09. The owner loses track once more than about three dev threads run at
once. He wants no cap on threads. He wants Jarvis to know what a dev session is for, watch its
threads and brief him, and to stop thread starts from running the machine out of memory.

Built on the initiative board (`jarvis/v3/manager.py`, EM-1). No hooks, no new approval cards,
no phone screen changes: the phone gets the existing feed item and chat text paths.

## Decisions

1. **One open session at a time.** `session_start` refuses while one is open and names it;
   the model ends it first. A session records its goal, start time, the initiatives and
   threads named at the start, and the latest brief and wrap.
2. **Threads join a session by time, not by hook.** A session's threads are: threads named at
   `session_start`, threads linked to the session's initiatives, and every non-message,
   non-driver thread in the work ledger that started while the session was open. Initiatives
   created while the session is open join it too. Nothing in `work.py` has to remember the
   session, so a start from chat, voice, phone, a proposal or a queued start is linked the same
   way.
3. **Neon writes through `agy -p`, not a T3 thread.** The brief is a one-shot text job with no
   tools. A T3 thread per brief would add a visible thread to T3 for every update, which is the
   clutter this work removes, and would take an agent process (memory) for a six-second answer.
   `agy -p --model gemini-4-neon --output-format json --sandbox --json-schema <schema>` runs in
   a memory-capped systemd scope with a timeout, from an empty private directory. Neon returns
   a headline and one next-step line per thread; Jarvis renders the facts (states, PR links)
   itself. Any failure, timeout or malformed answer falls back to a deterministic brief built
   from the same facts.
4. **One feed item per session.** `Feed.supersede(old_id, fields)` posts the new revision and
   closes the old one (`done`, resolved by `jarvis`, kept out of the recent list) in one write.
   While a session is open, `work_watch` posts no per-thread feed line for the session's
   threads; the session job folds the change into the session item instead. Completion
   messages in T3 and voice announcements are unchanged.
5. **Proactive updates are batched.** The session job runs every 60 s. It rewrites the item
   only when the session's state signature changed (a thread changed category, a PR changed
   state, a queued start was added, started or failed) and at least `DEBOUNCE_S` (180 s) has
   passed since the last post, so changes that land together arrive as one update.
6. **Memory gate on coding-thread starts.** `WorkService.start` and `start_delegate` check
   `resources.memory_gate()` (MemAvailable floor 6 GiB) just before T3 is asked. Below the
   floor the plan is saved to a private queue and `StartQueued` is raised; the chat tools
   answer "Queued: ..." instead of an error. The session job starts the oldest queued start
   when memory is back above the floor, one per tick so the next reading sees the new thread's
   memory. No thread count cap. Message threads (Jarvis's email-style notices) are not gated:
   they are short Sol replies and their delivery has its own retry rules.
7. **The wrap is saved to the board.** `session_end` writes the wrap (merged, still open,
   waiting on the owner, where to pick up), saves it on the session record and as a note on
   each of the session's initiatives, and replaces the session feed item with it. The next
   `session_start` returns the previous wrap.

## Interfaces (fixed before the build)

See the task cards in the PR description. Summary:

- `work.StartQueued(WorkError)`, `work.QueuedStart`, `work.QueueEvent`, `work.StartQueue`;
  `WorkService(memory_gate=None, queue=None)`, `queued_starts()`, `queue_failures()`,
  `drain_queue()`.
- `Feed.supersede(old_id, fields, *, actor="jarvis")`.
- `work_watch.Watcher(..., fold=None)`.
- `jarvis/v3/sessions.py`: `SessionStore`, `SessionService(start, status, end, tick, owns)`,
  `NeonWriter`, `default_writer()`, `default_pr_state()`.
- Chat and voice tools `session_start`, `session_status`, `session_end` (`chat.SESSION_TOOLS`).
- Job `session` (every 60 s): drain one queued start, then tick the open session.

## Review r1 (GPT-6.2 Sol, high): fixed and deferred

Sol r1 found 10 counterexamples, all confirmed failing. Fixed in this PR (tests in
`tests/v3/sm1_r1_*_check.py`): proposal starts no longer use the start queue (an approved proposal
waits for its next sweep, an automatic one fails with reason `memory`), waiting threads are never cut
by the 20-thread brief limit, feed text the feed refuses falls back to plain text, a tick never posts
after the session ended, a wrap closes the item a tick posted while the wrap was written, malformed
Neon thread ids are ignored, only merged PR states are cached, and the saved PR list stays readable.

Deferred (edge cases; failing tests kept outside the suite in `2026-12-09-session-manager-parked/`):

- **Delegate memory recheck after the delegation lock.** A hand-off that passes the memory gate and
  then waits on the delegation lock starts even if memory fell below the floor meanwhile. Needs a
  start racing another hand-off at the moment memory drops. Test:
  `delegate_lock_wait.py::test_delegate_rechecks_memory_after_waiting_for_the_delegation_lock`
  (the other two tests in that file are the fixed findings, in their pre-fix form).
- **A Neon child that ignores SIGTERM outlives the timeout.** `timeout` sends SIGTERM at its deadline
  and the subprocess timeout kills only the wrapper. `agy` exits on SIGTERM and has its own
  `--print-timeout`, so this needs a hung writer that also ignores signals. Test: `neon_sigterm.py`.

## Review r2 (GPT-6.2 Sol, high, fixes only): deferred

r2 confirmed every r1 fix (all r1 tests pass, approval age and queue order preserved). It found two
new MEDIUM cases, deferred under the two-round limit because neither is big damage. Tests:
`2026-12-09-session-manager-parked/r2_feed_fallback_and_pr_timeouts.py`.

- **The plain-text feed fallback drops non-thread text.** When a title holds text the feed refuses
  (an emoji joiner), the retry also blanks an open initiative question in `why_now` and the wrap's
  pickup line. The full brief from `session_status` and the saved wrap still carry them.
- **Closed PRs are asked about every tick.** With merged-only caching, each closed PR costs one `gh`
  call per minute; when GitHub is unreachable each waits its 15 s timeout, delaying the scheduler's
  other jobs. Cache closed states for a few minutes, or bound the gh calls per tick.
- r2's mutant: changing the automatic low-memory failure reason from `memory` to `failed` passes the
  r1 tests (the reason is only shown in the proposal's news line).
