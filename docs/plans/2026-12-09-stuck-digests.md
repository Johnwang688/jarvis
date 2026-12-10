# Stuck daily digests (2026-12-09)

The owner reported about ten "Morning brief" and "Evening wrap-up" items on the phone Feed
that stayed after everything else was settled, each reading "0s ago", with no way to settle them.

## Cause

Daily digests are message threads (`MessageService`), not feed cards, so the feed's settle logic
never saw them. They list under the phone Feed's Messages section, which shows the newest twelve
by start time. Nothing ever closed a digest ("closing old digests are outside B4").

The ones that stuck had start times years ahead. Three unit tests (`b4_prompt_regression`,
`b4_schedule_regression`, `l3_review_wrap_up`) and the job-wiring tests call `daily_briefs.run`
with a fixed fake clock and no `messages=`, so on a machine with a real T3 they started real
message threads and wrote them to the real work ledger with 2030 timestamps. They sorted first
and filled the list, and the age (`now - started_at`) was negative, which the phone prints as "0 s".

## Fix

- The work ledger gets a `close` event. A closed thread stays in the ledger (the daily cap and
  the notice key still count it) and leaves the owner's work list.
- A digest is a message thread whose fallback card has `kind: "digest"`. Its kind is the text before
  " · " in the card's ask ("Morning brief", "Evening wrap-up", "Learning digest").
- Sending a digest closes the older open digests of the same kind (`MessageService._send`).
  A failure to close never fails the send.
- `POST /v3/owner/work/close` (and `/m/api/work/close`, session tier) closes one digest. The phone
  Messages list shows Dismiss on digests only.
- The work watcher runs a one-time cleanup when it starts: every open digest but the newest real
  one of each kind is closed. The ledger is copied to `threads.jsonl.bak-<UTC time>` first, and only
  when something will close, so a second run changes nothing. Digests dated ahead of the clock
  never count as the newest.
- `WorkService._start` refuses a start more than a day ahead of its clock, before T3 is called, so
  a test run with a fake time cannot start real threads again. The three tests also pass a fake
  `messages` now.

## Not done

The leaked threads still exist inside T3 itself. Closing only hides them
from Jarvis's lists. The owner can archive them in T3.

## Deferred (review round 1, low impact)

Sol's failing tests for these are kept outside the branch, in the lead's cache folder
(`stuckdigest-r1.report.md`). None can happen with ordinary use.

- Cleanup skips a ledger that holds only recovered starts (`message-starts.jsonl` with no main file).
- A digest dated less than a day ahead of the clock can displace the newest past digest in the cleanup.
- A backup whose sync fails leaves a timestamped copy that was not confirmed.
- Two overlapping closes of one digest can append two close events.
- The ledger itself accepts a close for a non-digest; only the route refuses it.
- A digest dismissed in the second or so while the watcher reads a failed relay's history can still post its
  fallback card once (review round 2; a lock around the check and the post would close it).
- The cleanup's retry count is three ticks in all, counting the first failure.
