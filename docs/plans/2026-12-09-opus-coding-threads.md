# Coding threads on Claude Opus 5.5 (2026-12-09)

Owner request: every coding thread Jarvis starts runs on Claude Opus 5.5 at high effort and is told to
follow `/claude-workflows`, so routing to cheaper workers happens inside the thread.

## Decisions

- Delegations (`delegate`, general workspace and named projects) start `claudeAgent` / `claude-opus-5-5`.
  Message threads and screen tasks keep their models. Legacy drive threads still display as Sol.
- Every `claudeAgent` start passes `--option effort=<level>`: the project's `effort` from the registry, or
  `high`. A Codex project passes `reasoningEffort` only when it sets an effort. A named delegation keeps the
  project's effort only when the project is itself a Claude project; a Codex effort belongs to a different
  model, so the hand-off uses `high`.
- `effort` is an optional registry field (`jarvis work add --effort`). Old files load unchanged and projects
  without it are written in the old shape. Plans carry no effort, so stored proposal previews keep loading;
  the effort is read from the registry at start time.
- `WORKFLOW_PREAMBLE` begins the text sent for registered starts and delegations. Proposal starts keep the
  owner-notify directive first and add the rules after the proposed work. Message threads get none. The
  approval card shows the brief without it, as it already did for `DELEGATE_PROMPT`.
- `brief_sha256` of a non-proposal start stays the hash of the plan brief, so the executor's recovery match
  still works.
- A named delegation to a project with no worktree base is refused: hand-offs never run in the owner's own
  checkout. An unknown project name lists the registered ones (delegate and work_start).

## Deferred review findings (Sol r1)

- A named delegation preview made before the upgrade (Sol provider in the plan) is refused as a changed plan
  after it. It fails closed, and pending approvals do not survive the daemon restart that ships this.
  Test kept outside the branch: `opus_r1_legacy_delegate_check.py`.
- The unknown-project message reads the registry twice; a registration in between can list the name it just
  called unknown. Message text only. Test kept outside the branch: `opus_r1_registry_snapshot_check.py`.
