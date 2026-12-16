# Jarvis v4 plan: a warm voice agent on the PC (2026-12-15)

The owner approved milestone 1 on 2026-12-15. v3 code stays as it is. The
2026-11-28 idea of a cloud core with local daemons is parked.
Milestone 1 is built, waiting for its live run: [notes](../notes/v4.md),
[acceptance steps](2026-12-15-jarvis-v4-m1-acceptance.md).

v4 is a small local program: ears and mouth on the PC, one Claude session that
stays warm, and the owner's T3 connector for everything it does. No HUD. It
starts from the command line and shows a pop-up.

## What the measurements say

| Measured on the owner's machine, December 2026 | Median or range |
|---|---|
| v3 voice, end of speech to first sound | 1.7 s without tools, 3.6 s with |
| New T3 thread, time to first activity | Claude 9 s, Codex 12 s |
| T3 thread used in the last 2 min / 2 to 5 min ago | Claude 2.2 / 3.6 s, Codex 2.3 / 14 s |
| Claude Duet, 20-question desktop quiz, better of two runs | 2 min 13 s |
| One click through the connector | 0.15 s, or 1.0 s with a screenshot |
| Whisper turbo, 3 s command / Kokoro, one sentence | 0.3 to 0.5 s / 0.07 to 0.16 s |

- Duet did the fast desktop work by calling the connector's screen and mouse
  tools itself, without a T3 thread. v4 should do the same.
- T3 shuts down an idle agent process after 2 minutes, and no setting for it was
  found. A T3 thread can't be the warm part.
- Speech models are already fast. About 100 of the quiz's 133 seconds were the
  model thinking between steps.

## Components

| Piece | Job | Source |
|---|---|---|
| Voice layer | Wake word, speech in and out, interrupting | Reuse v3 `voice/` and `windows/v3voice_*` |
| Brain | One warm Claude CLI session that answers, uses the PC or hands off | Adapt v3 `voice/claude_brain.py` |
| Hands and long work | PC tools, and T3 threads for coding and research | Reuse the connector |
| Command line | `jarvis v4 start`, `stop`, `status`, `say "..."` | New, small |
| Pop-up | Listening, working, speaking, needs a yes | Restyle v3's |
| Telemetry | Time every task and each stage of it | Reuse the connector's log, plus one record type |

**No separate router (owner, 2026-12-15).** One model with tools decides between
answering, using the PC and starting a thread as part of its normal reasoning, the
way Duet does. Earlier routers slowed requests down and judged them badly. No
code, rule or second model classifies a request first.

New code goes in `jarvis/v4/`. The v3 daemon keeps its scheduled jobs, and only
one version's voice runs at a time.

## Dictation (owner, 2026-12-15)

"Type this into ..." puts the owner's words into the focused app, or into the app
he names after bringing it to the front. The connector's `type_text` tool already
does the typing. The pop-up must never take focus, as in v3.

Cleanup is on by default and lives in a skill, loaded when the session starts so
it adds no wait. Draft of the skill:

> Type only what he dictated, without the request around it. Remove ums,
> repeated words and false starts. When he corrects himself, keep the correction.
> Fix punctuation and capitals. Never reword, shorten, add or change the meaning.
> Keep his exact words wherever possible, slang included. If unsure, leave it in.
> Don't press Enter unless he asks. If he says "verbatim" or "exactly", type the
> transcript unchanged.
>
> - Heard: "um can you move the the meeting to Tuesday no wait Thursday at three"
>   Type: "Can you move the meeting to Thursday at three?"
> - Heard: "i think the uh the arm is kinda slow like it takes two seconds"
>   Type: "I think the arm is kinda slow, like it takes two seconds."
> - Heard: "type verbatim um i guess so"
>   Type: "um i guess so"

Two things to settle in the build:

- Whisper often drops ums by itself, so verbatim means the transcript as heard.
- The connector holds typing into a terminal for approval. The owner decided in
  November that dictation may type into any app, terminals included, so the
  connector needs a dictation case. Enter in a terminal stays held.

## Telemetry from day one (owner, 2026-12-15)

v4 signs in to the connector as its own client and uses the connector's timing
log. It builds no second system.

**Works today, unchanged.** Every PC action is logged with its checks, input,
settle and screenshot times. `search_logs`, `get_logs` and the JSON endpoints read
it back. The quiz timer accepts any client.

**Missing.** Other programs can't write to the log, and it only knows PC actions
and quiz runs. The connector needs one new record type, `task`, one authenticated
way to add it, and a task id on each PC action. v4's code adds the id and takes the
times, so nothing depends on the model remembering to.

One `task` record per request:

| Field | Meaning |
|---|---|
| Total | From the owner's last word to the model confirming the result |
| Request length | How long he spoke, kept apart from the total |
| End-of-speech wait, speech to text | Silence before acting, then transcription |
| Model | Time to first output, total time, number of steps, tokens |
| PC actions | Count and total time, linked to the connector's own entries |
| Speech out | Time to first sound, and total |
| Waiting on the owner | Approval time, so it can be left out |
| Unexplained | Time no stage accounts for |
| Labels | Chat, computer, dictation or thread; model; warm or cold; outcome |

Stages can overlap, since Jarvis may speak while it clicks, so they need not add up
to the total. Typed requests start when the command is received and leave the speech
fields empty. A T3 thread's record ends when the thread finishes. Like the rest of
that log, records hold numbers and fixed words, never what was said or typed.

`jarvis v4 timings` shows recent tasks with the slowest stage marked.

**Comparing with earlier runs.** v4 takes the quiz the way Duet did: it sends
`QUIZ START` and `QUIZ DONE` through the connector, so both use the same clock and
rules. With its own sign-in, other agents' clicks are never counted as v4's. Duet's
runs took 2:13 (19 of 20 first time) and 3:15 (20 of 20, with interruptions). One
run proves little with that spread, so each v4 model gets three.

## Staying warm

v4 owns its Claude process, so T3's 2-minute rule doesn't apply. It keeps one
active session and one connected spare. If the active one fails or grows too
long, the spare takes over with a short recap and another starts in the
background. T3 threads start cold: Jarvis says "on it" at once and reports when
they finish. Holding them open would take a message every 2 minutes, all day.

## Models on an 8 GB GPU

Windows and open apps used 2.4 GB, leaving about 5.7 GB. Start with v3's set:
Silero for voice detection, Whisper large-v3-turbo (about 1.2 GB) and Kokoro
(about 0.6 GB).

- **Qwen3-TTS 0.6B** reports 97 ms to first audio. A third-party guide asks for
  4 GB, which beside Whisper leaves about 0.5 GB. Test it here, and listen to it
  against Kokoro, before switching.
- **Parakeet Realtime EOU 120M** transcribes during speech and detects the end of
  a sentence. v3 already speaks the first sentence while the rest is written, so
  this is the missing half of streaming.

## CLI backend and limits

Use the Claude CLI on the subscription. Anthropic's help page (October 30, 2026)
says this draws from normal plan limits, so voice shares them with coding
threads. Use a small model, skip screenshots when a click doesn't need one, and
show usage in `jarvis v4 status`.

An API fallback, off by default, would cost less than feared. At Duet's pace of
22 actions a minute, a rough estimate is $13 an hour on Sonnet 5.5 and under $1
on Haiku 5.5 (30k cached tokens, 2k new and 150 written per step).

## Milestones

1. **Warm hands, typed.** `jarvis v4 say "..."` sends text to a warm session with
   the connector's tools, with telemetry on from the first run. No microphone or
   pop-up. Pass: a median quiz time of 2 min 13 s or less over three runs, each
   ending 20 of 20; every task in the log with its stages timed and under 10%
   unexplained; a first action within 2 s; one T3 thread started and
   reported back; ten sample dictations typed into Notepad with no reworded text.
   Run on Haiku 5.5 and Sonnet 5.5. This goes first because slow
   computer use is what failed in v3.
2. **Voice on.** Connect v3's ears and mouth. Pass: ten spoken commands in a row,
   each with first sound within 2 s in the log, and five real dictations into different apps.
3. **Pop-up.** Build the chosen design, and approve risky actions there instead
   of on the connector's web page.
4. **Streaming transcription**, then the Qwen3-TTS test.

## Open questions

1. Pop-up: v3's pill, the pill plus live words and current task (proposed), or a
   panel that also lists threads? Choose from mock-ups.
2. If both models pass milestone 1, use Haiku 5.5 (proposed, lower plan use) or
   Sonnet 5.5?

Sources: [Claude plan use](https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan),
[Qwen3-TTS](https://arxiv.org/abs/2601.15621),
[its memory needs, third party](https://dev.to/gary_yan_86eb77d35e0070f5/qwen3-tts-complete-guide-to-open-source-text-to-speech-model-9oe),
[Parakeet EOU](https://huggingface.co/nvidia/parakeet_realtime_eou_120m-v1).
