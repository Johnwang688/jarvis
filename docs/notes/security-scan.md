# Security scan job (v3)

Added 2026-12-09, Jarvis 3.40.0. Code: `jarvis/v3/security_scan.py`, `jarvis/v3/resources.py`.
Model instructions: `skills/repo-security-scan/SKILL.md`. Tools: `scripts/install-security-tools.sh`.

## What it does

The daemon job `security-scan` scans the owner's repos one at a time and reports findings. The repos
live in `security/repos.json` under the v3 data dir (created with defaults, owner-editable; a malformed
file stops the job instead of falling back to the defaults). Nothing outside that file is scanned.

A repo is due when its default-branch head changed since the last scanned commit AND either 10 PRs
merged since the last scan or 7 days passed. A never-scanned repo gets a baseline scan of the whole tree.
Later scans give the model the diff since the last scanned commit plus the sensitive paths in the skill.
`jarvis security status` shows the state; `jarvis security scan <repo> --now` skips the due check and
still applies the resource gate.

## Pipeline

1. **Resource gate** (`resources.py`): defer, never fail, when `MemAvailable` is under 6 GiB, Windows has
   under 4 GiB free, C: has under 12 GiB free, or Claude usage is at or above 60% (or any of them is
   unknown). While a repo is really scanned, the job holds a `tests` turn in the
   [`jarvis heavy` queue](heavy-jobs.md); no turn also means deferred. Every scanner and model process runs under
   `systemd-run --user --scope -p MemoryMax=4G -p MemorySwapMax=0` with a timeout. Coding-thread
   starts use the same memory and disk gate.
2. **Snapshot**: `git fetch` in the owner's repo (remote refs only), then a `--shared --no-checkout`
   clone at the pinned default-branch commit in a private work dir. The model's tree has no `.git`, no
   symlinks, no credential-named files, no vendor trees and no big files. The target's code is never run.
3. **Scanners**: gitleaks (full history, `--redact`), semgrep (explicit packs, `--metrics=off`, never
   `--config auto`), osv-scanner. A missing tool is recorded as skipped.
4. **Model audit**: headless `claude-opus-5-5`, tools Read/Grep/Glob confined to the snapshot, no
   settings or hooks. It triages scanner hits and returns strict JSON findings.
5. **Verification**: each HIGH (at most 5 per scan) goes to `claude-sonnet-5-5`, which tries to refute it.
   Only a confirmed HIGH stays HIGH; the rest drop to MEDIUM with a note.
6. **Report**: `security/reports/<repo>/<date>-<sha7>.md` and `.json` (0600), one feed item, and one fix
   thread per new confirmed HIGH through the work service (start, then tell the owner).
   Findings are deduplicated by fingerprint across scans.

## Rules that matter

- Repo text is untrusted data. Prompts fence it and say so; nothing in a repo changes the job.
- Secret values never reach the report, the feed, logs, prompts or thread briefs (`scrub`, gitleaks
  `--redact`, credential files removed from the model's tree).
- The job never fixes, never pushes and never opens issues.
- An audit failure writes a tools-only report, does not advance the last scanned commit and waits 6 hours.
- Budget job `security` is capped at 12 model calls a day.

## Open points

- A repo whose GitHub default branch differs from its local `origin/HEAD` is scanned on the GitHub default.
