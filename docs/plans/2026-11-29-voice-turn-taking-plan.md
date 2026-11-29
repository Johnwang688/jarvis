# Voice turn-taking, transcript and pop-up plan (2026-11-29)

Owner-approved plan for the next round of v3 voice work (`jarvis/v3/voice/`).
Decisions were made in chat on 2026-11-29 and are recorded below. Nothing here
is built yet.

## Problems reported

1. Voice capture ends mid-sentence after a brief pause.
2. Jarvis struggles to hold a conversation.
3. Spoken replies stop mid-word.
4. The pop-up shows the mic state late and unclearly.

## What the code does today

| Area | Current behavior | Where |
|---|---|---|
| End of speech | Turn ends after 500 ms of silence (setting range 300–1000 ms, env up to 1500 ms) | `hearing.py` (`V3_END_SILENCE_MS`), `settings.py` |
| Acting | The final transcript is sent to the brain at once; silence is the only signal | `hearing.py`, `turns.py` |
| Follow-up | 8 s window to reply without the wake word | `config.V3_FOLLOW_UP_S` |
| Conversation memory | Claude voice session starts fresh after 10 min idle; nothing kept on disk | `turns.py` (`FRESH_AFTER_S`), `turns.trace()` in memory only |
| Barge-in | Right Ctrl, a stop word, or a "Jarvis…" request stops playback; echo tail is 0.3 s | `session.py` (`_barge`, `ECHO_TAIL_S`) |
| Pop-up state | Shows *listening* only after the wake word is decoded (partials every 500 ms) | `session.py` (`_publish_state`) |

## Owner decisions (2026-11-29)

- **VT-D1** Keep a voice transcript: text and timings only, never audio, both
  sides (owner and Jarvis), owner-only store on the local machine, deleted
  after **30 days**.
- **VT-D2** Barge-in triggers stay Right Ctrl, a stop word, or a "Jarvis…"
  request; echo checks get stricter so Jarvis's own voice cannot trigger one.
- **VT-D3** Follow-up window stays **8 s**.
- **VT-D4** A fresh voice session gets a recap of the **last 3 exchanges**.
- **VT-D5** End-of-command detection uses **word rules plus a small local
  end-of-turn (prosody) model**. No extra cloud call per turn.
- **VT-D6** **Think early, act after:** once the turn is probably over, the
  brain may run read-only tools; any tool that changes state is held until the
  turn is confirmed over.
- **VT-D7** Maximum silence wait before acting is about **3 s**.
- **VT-D8** "go" or "that's it" at the end of a command ends the turn at once;
  the cue word is dropped from the request.

## Work packages (one PR each)

### VT-1 Voice log and cutoff tracing

- Append one record per turn to a private file under the v3 data directory
  (0600, owner-only), pruned past 30 days. Fields: heard text, spoken reply,
  end reason (silence, max length, key release, cue word), silence and decode
  timings, time to first audio, echo state.
- Record every early playback stop with its trigger (key, stop word, wake
  request, flush, link timeout, playback failure) and the decoded words.
- `jarvis voice log` prints recent records for the owner. No agent tool reads
  the log; only VT-4's recap uses it.
- Use the cutoff data to fix mid-word stops (VT-D2). The prime suspect is the
  short echo tail letting Jarvis's own audio be heard as a wake request. The
  fix may ship here or as a small follow-up PR.

### VT-2 End-of-command detection and held actions

- Completeness score from: word rules (trailing conjunction, article,
  preposition, filler or half clause means incomplete), a local end-of-turn
  model on the audio, and explicit cues (key release, VT-D8 words).
- Wait after silence by score: about 400 ms if complete, about 900 ms if
  unclear, up to about 2.5 s if incomplete, hard cap about 3 s (VT-D7).
- Speculative start (VT-D6): the brain starts on a probably-complete turn.
  Read-only tools run; state-changing tools wait for confirmation. If the
  owner keeps talking, the new words join the same request through the
  existing steer path, held actions are discarded and re-decided.
- Holding is in addition to approval cards, never a replacement. A held tool
  that needs a card still asks after the turn is confirmed.
- Raise the end-silence setting range to cover the new waits.
- Model choice is open: compare candidates on license, size, latency and fit
  with the existing GPU voice environment before building.
- Tune the waits from VT-1's recorded mid-command and end pauses.

### VT-3 Pop-up mic state

- Show "hearing you" from the voice detector's first speech frame instead of
  after the wake-word decode.
- Live input level bar.
- Distinct looks for muted, push-to-talk held, follow-up window (with
  countdown), working and speaking. Keep the aurora glass style.

### VT-4 Conversation recap

- When the voice session starts fresh (idle reset or restart), include a recap
  of the last 3 exchanges from the VT-1 log, marked as earlier conversation and
  treated as data.

## Tests

- Fakes and synthetic audio only; temporary HOME and config; no live daemon.
- VT-1: retention pruning, file mode, every cutoff trigger recorded.
- VT-2: incomplete phrases wait, complete phrases end fast, hard cap holds,
  cue words end and are dropped, a state-changing tool never runs before
  confirmation (with a mutation check), continued speech discards held tools.
- VT-3: state published on the first speech frame.
- VT-4: recap limited to 3 exchanges and absent when the log is empty.
