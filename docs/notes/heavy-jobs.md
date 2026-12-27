# Heavy jobs: `jarvis heavy`

A Linux-only memory check misses Windows memory pressure, and heavy jobs compete for the last free space on
C:. This command checks all three and lets heavy jobs take turns. Code: `jarvis/v3/heavy.py` (rules, queue,
runner), `jarvis/v3/turn_guardian.py` (what outlives a killed runner) and `jarvis/v3/resources.py` (readings).
Tests: `tests/v3/heavy_check.py`.

## Commands

- `jarvis heavy check [--kind K] [--json]` prints `GO` or `WAIT`, the reason and the readings. Exit 0 or 75.
  It takes no turn, so the answer can be out of date a moment later. The default kind is `build`.
- `jarvis heavy run --kind K [--label TEXT] [--max-wait MINUTES] -- CMD ARGS` waits for a turn, runs CMD and
  returns its exit status (128+n for a signal). It gives up after 60 minutes unless told otherwise, with exit
  75 and the reason, and CMD is not started. The time counts from the start of the command; the first look at the
  PC always counts, so `--max-wait 0` works. 126/127: CMD could not be started.
- `jarvis heavy status [--json]` shows the readings, what runs and holds what, and who waits, in order, and why. The pid is
  that of `heavy run`, not of CMD; if it is dead, the job is shown as being stopped.

`--windows-gib`, `--linux-gib` and `--disk-gib` replace a kind's needs for one job. `--help` lists the needs, the
limits and the exit codes from the tables in the code.

`check` and `run` refuse a job at once, with exit 2, when its need plus what must stay free is more than the PC has in
all: it could never start and would only hold up the line. Windows is asked for its total only when `--windows-gib` is
above the kind's own need. An unknown total refuses nothing.

| Kind | Graphics card | Windows | Linux | C: |
|---|---|---|---|---|
| render | yes | 1.5 | 1 | 2 |
| build | | 1 | 4 | 2 |
| tests | | 1 | 3 | 1 |
| agents | | 1 | 4 | 1 |
| light | | 0 | 0 | 0 |

Figures are GiB. `light` (lint and the like) never waits and takes no turn.

## Rules

| | Windows | Linux | C: |
|---|---|---|---|
| Must stay free after the job's need, always | 3 | 4 | 11 |
| Must be left to start next to another heavy job | 6 | 6 | 20 |

- Need that running jobs have not used yet is kept for them. Linux: the need minus what the job's processes
  hold now. Windows: the full need for two minutes; after that the reading includes it. On C:, the full need
  for the whole run, because output is often written at the end.
- Renders run one at a time and need 3 GiB of free graphics memory.
- First come, first served per resource: a job waits behind an earlier one only when the earlier one is held up
  by something this job needs too. Tests pass a render that waits for the card. A job that could fit the PC but asks
  for more than is free now keeps its place on purpose, else small jobs would starve it; `--max-wait` ends that.
- A reading that fails means wait, for the kinds that need that resource.
- A job started inside another one (`JARVIS_HEAVY_JOB` is set for CMD) does not wait for its parents, for other
  jobs that have a nested job of their own, or for the queue. Its parent can't finish without it, so any of
  those waits could be for ever. The floors still apply, graphics memory included. Renders inside one render use
  its card and take turns with each other.

C: has the highest floor because a drop of about 5.5 GB (5.2 GiB) within 15 minutes has been observed. Its cause isn't
established. A job that starts at the limit still leaves about 5.8 GiB after its own need and one such drop.

## When something dies

A job's turn is a kernel lock on its record in `/tmp/jarvis-heavy-<uid>`, so it ends with the processes that
hold it. If the runner is killed, a small guardian process stops CMD's session (10 seconds, then kill) and only
then frees the turn. It shows up as `turn-guardian`, without the job's label or command, so `pkill -f` aimed at a job
misses it; CMD starts only once it is watching. A signal to the runner ends the session the same way, and so does
the end of CMD itself by a signal. A waiting job that is killed leaves the line. One that is suspended keeps its
place, but after a minute others may pass it. Whatever CMD leaves in the background when it exits by itself, with any
status, keeps running and holds no turn.

## Automatic or not

- Automatic: coding-thread starts and the security scan check for 6 GiB Linux, 4 GiB Windows and 12 GiB on C:. The
  scan also holds a `tests` turn while it works. `jarvis agent install` holds a `build` turn for the HUD build
  and waits up to 10 minutes.
- Render scripts that take a lock file of their own with flock(1) and this command exclude each other. A render
  takes every existing file that matches `/tmp/*-blender.lock` or `/mnt/c/*/gpu.lock`, and the paths listed in the
  optional private file `~/.config/jarvis/render-locks`: absolute paths, one per line; blank lines and lines that
  start with `#` are skipped. A listed path under `/tmp` is created when missing; any other counts only if it
  exists. If the list can't be read or has a line that is not an absolute path, renders wait and say so.
- By hand, with `jarvis heavy run`: everything else, including test sweeps and the benchmarks (`jarvis bench`,
  `rolebench`, `longbench`, `stebench`, `swecompare`, `scripts/bench_laya_voice.py`).

The permission rules read `jarvis heavy run -- CMD` as a runner: what is refused behind `timeout 5` is refused
behind it too, and nothing is allowed because of it (`jarvis/rules.py`, `_HEAVY_RUN`).

## Known gaps

- Agents have to use the command. Nothing stops a heavy job that is started without it.
- A sandbox with its own `/tmp` has its own queue. The memory and disk checks still work there.
- `/tmp` clears at restart. A render script that creates its own lock file only after our render has started is not
  seen, unless its path is in `~/.config/jarvis/render-locks`.
- An old script that takes the render lock with `flock -n` inside `jarvis heavy run --kind render` finds it taken
  and gives up; one that waits for the lock gets it. An old script that already holds the lock and then calls
  `jarvis heavy run --kind render` waits until the time is up.
- Our render takes a lent lock back when the script is done with it, but an outside render that was already in line for
  that lock may get in between.
- Processes that CMD moves to a session of their own (`setsid`) are not stopped with it.
- Killing the runner and its `turn-guardian` together, but not CMD, leaves CMD running without a turn.
- On a machine without `/mnt/c` every kind but `light` waits, unless the Windows and C: needs are set to 0.

`JARVIS_HEAVY_DIR` moves the queue (and its render locks) to another private folder; no lock file outside it is
looked at. With it set, `JARVIS_HEAVY_FAKE` names a JSON file with test readings: `windows_gib`, `linux_gib`,
`disk_gib`, `vram_gib`, and optionally the totals `windows_total_gib`, `linux_total_gib`, `disk_total_gib`.
