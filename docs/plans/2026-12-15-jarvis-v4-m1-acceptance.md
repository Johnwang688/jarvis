# Jarvis v4 milestone 1: live acceptance (2026-12-15)

Everything below moves the real mouse and types on the owner's PC, so run it when
nobody is using the PC. It takes about 40 minutes. The plan and pass marks are in
[the v4 plan](2026-12-15-jarvis-v4-plan.md#milestones).

Run the commands in a terminal, in the folder that holds this branch. Until v4 is merged and
installed, the plain `jarvis` command doesn't know `v4`, so define it for that terminal first,
with the Python of the installed Jarvis:

    jarvis() { PYTHONPATH="$PWD" ~/projects/Jarvis/.venv/bin/python -m jarvis "$@"; }

## Before the first run

1. The connector and its Windows half are running. The connector version that
   accepts task records must be live for the timing checks. With an older one,
   everything else works and the records wait on this machine until it is updated.
2. Sign in once: `jarvis v4 link`. It asks for the connector's password. Nothing is
   printed, and the password isn't kept.
3. `jarvis v4 start`, then `jarvis v4 status`. It should say `connector: ok` and
   `PC tools: yes`, and show plan usage. Skip the quiz if the week's use is near its
   limit: six runs use the same plan as the coding threads.

If something goes wrong in a run, Ctrl+C in the `say` terminal stops the request, and
`jarvis v4 stop` stops everything.

## 1. One T3 thread, started and reported back

This also makes the thread that the quiz timer needs.

    jarvis v4 say "Start a T3 thread titled Quiz timer in the jarvis project, with the model claude-haiku-5-5. Its task: reply only OK to this and to every later message, and use no tools."

Pass: a short reply at once, a `Watching:` line with a link, then a report when the
thread finishes, without asking for it. Copy the thread id from the link.

## 2. Six quiz runs

Three on each model, each on a fresh session. Before each run, open the quiz at its first
question in the browser, put that window in front, and leave the mouse alone.

    THREAD=paste-the-thread-id-here
    MODEL=haiku          # then sonnet
    jarvis v4 stop; jarvis v4 start --model $MODEL
    sed "s/THREAD_ID/$THREAD/" tests/v4/live/quiz.txt | jarvis v4 say -
    jarvis v4 timings --limit 3

The time that counts is the connector's own, from `QUIZ START` to `QUIZ DONE`: ask any
agent with the connector's tools for `search_logs` with kind `quiz`. Discard a run that
someone interrupted, and run it again. If a run stops halfway, close its timer before the next:

    jarvis v4 say "Call message_thread on thread $THREAD with the message: QUIZ ABORT"

| Model | Run | Time | First-time score | Ended 20/20 | First action | Unexplained |
|---|---|---|---|---|---|---|
| Haiku 5.5 | 1 | | | | | |
| Haiku 5.5 | 2 | | | | | |
| Haiku 5.5 | 3 | | | | | |
| Sonnet 5.5 | 1 | | | | | |
| Sonnet 5.5 | 2 | | | | | |
| Sonnet 5.5 | 3 | | | | | |

Pass, for each model: the middle time of three is 2 min 13 s or less, every run ends 20 of
20, the first action comes within 2 s, and under 10% of each run is unexplained.

## 3. Ten dictations into Notepad

Open an empty Notepad window and click inside it. The second column of the sample
file is what should appear.

    while IFS=$'\t' read -r heard wanted; do
      echo "wanted: $wanted"
      jarvis v4 say "Type into Notepad: $heard" < /dev/null
      jarvis v4 say "Press Enter in Notepad" < /dev/null
    done < tests/v4/live/dictation.tsv

Pass: all ten lines are there, with the fillers and false starts gone and no word
reworded, added or lost. Different punctuation is fine, and so is 4472 in digits. The ninth line must keep its
`um`. Dictating into a terminal isn't part of this: the connector still asks first there.

## 4. The log

    jarvis v4 timings --limit 40

Pass: one row for every request above, each with its model and action times, and
`timing records not sent yet: 0` in `jarvis v4 status`.

Then `jarvis v4 stop`.
