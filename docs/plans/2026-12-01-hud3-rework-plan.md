# HUD v3 rework: work list and detail, darker glass, rust-anim orb

Plan, 2026-12-01. Written by the lead for a separate implementing team. Read
this whole document, then `AGENTS.md`, before starting any package.

Mockup: [2026-12-01-hud3-rework-mockup.html](2026-12-01-hud3-rework-mockup.html)
(open it in a browser). It is a static copy, so its orbs are placeholders, and
every thread, memory and skill in it is fake.

## 1. Owner decisions (2026-12-01): do not reopen

| # | Decision |
|---|---|
| D1 | Rework both the layout and the look of `hud3/`. v2's `hud/` stays frozen. |
| D2 | Coding work is the main view. The layout is **direction B, "list and detail"**: a thread list, the selected thread's detail, then briefs above chat on the right. |
| D3 | Darker background with more contrast. Text is a soft white (around `#e4e9ec`), never `#ffffff`. |
| D4 | The owner's **rust-anim** WebGL2 orb replaces the current canvas `Orb` in the top bar. A small copy of it is the chat's **thinking indicator**. |
| D5 | Text typed in the detail panel's reply box goes **straight to the T3 thread, with no approval card**. It's the owner's own typing, sent through an owner-only route that agents can't reach. Chat's `work_send` keeps its card. |
| D6 | Build real **Vault** and **Skills** views. The vault gets owner **edit and archive**. Skills is read-only. |
| D7 | Leave out **Stop** and **Open in T3**. The T3 CLI has only `list`, `start`, `send` and `show`, with no interrupt and no app link. Add them only if T3 later gains those commands. |
| D8 | Requests that T3 itself raises (its provider approvals) are **not** answered from the HUD. The detail panel shows "T3 is asking (n)" and the owner answers in T3. |

D9, the CSP for the orb, is in §6.

## 2. What exists today

- `hud3/src/App.tsx` has one screen: a top bar (`Orb`, title, status), then a
  `feed | chat | rail` grid. The rail holds `VoicePanel`, Cron (`Jobs`),
  `WorkPanel` and two empty placeholders, Vault and Skills.
- `hud3/src/main.tsx` imports v2's shared `@hud/theme.css` and then
  `hud3.css`, and starts `installAppearance()` (the owner's colours) and
  `startAurora()` (the fluid background).
- `hud3/boundary.ts` (`bundleGuard`) lets hud3 import only `hud3/**`,
  `hud/src/theme.css` and `hud/src/{components,lib,aurora,syntax}`.
- `hud3/src/api.ts` maps API names to paths. `paths` entries are served to
  both the window (`/v3/owner/*`) and the phone (`/m/api/*`). `windowPaths`
  entries are served to the window only.
- `GET /v3/owner/work` (`owner_routes._work_snapshot`) returns registered
  projects and up to 50 ledger threads: `thread_id, project, title, message,
  status, waiting_on_owner, started_at, updated_at`.
- `jarvis/v3/work.py` `WorkService.show(thread_id, messages=4)` returns a
  `t3_client.State` with `status, waiting_on_owner, pending_requests, title,
  provider, model, messages[(role, text)], settled_at, run_count`. It already
  blanks drive-thread grant codes. `WorkService.send(thread_id, message,
  guard=None)` sends a message, and T3 queues it as the thread's next turn.
  The ledger's `Thread` also has `branch`, `drive`, `delegated` and `origin`.
- `jarvis/v3/vault.py` `Vault` has `entries(folder="")`, `read(name)`,
  `patch(name, old, new, reads, expected=...)`, `archive(name, replaced_by,
  expected=...)` and `safe_summary(text)`. An `Entry` has `location` (with
  `.ref`, `.kind` and `.name`), `description`, `source`, `body`, `updated`,
  `status`, `replaced_by` and `revision`. The root entries `USER` and
  `commitments` cannot be archived.
- `jarvis/v3/skill_store.py` has `records(...)` and `status(row)`. Use counts
  are in `.usage.json` as `{count, last_used}` (`record_use`).
- `jarvis/v3/hud.py` `CSP` has `script-src 'self'`, with no
  `'wasm-unsafe-eval'`, so wasm can't run in the window yet (§6).

## 3. Target layout (mockup, top canvas)

```
┌ orb  J.A.R.V.I.S.   [Work][Vault][Skills][Cron]        ⚠ 3 need you  🎙 Voice  ● up 6h ┐
├ Thread list (310) ─┬ Selected thread detail (fluid) ─────────┬ Briefs (320) ───────────┤
│ filter             │ project · state pill                    │ decision cards          │
│ Needs you   (n)    │ Title                                   ├ Jarvis chat ────────────┤
│ Running     (n)    │ Started · Branch · Model · Runs         │ transcript              │
│ Done today  (n)    │ T3 is asking (n)  ← when pending > 0    │ (orb) Thinking…         │
│                    │ Latest messages (you / thread)          │ approval cards          │
│                    │ [Reply to this thread…   sends now ↵]   │ composer                │
└────────────────────┴─────────────────────────────────────────┴─────────────────────────┘
```

- The tabs switch the left and center area: **Work** (above), **Vault**,
  **Skills** and **Cron** (the existing `Jobs` table, full size). The Briefs
  and chat column stays on every tab.
- The **Voice** pill opens the existing `VoicePanel` as a popover anchored to
  the pill. Its behaviour is unchanged.
- **Needs you** in the top bar counts threads waiting on the owner plus open
  decision briefs. Clicking it goes to the Work tab, filtered to Needs you.
- The window still never scrolls as a page, and each pane scrolls inside
  itself. Keep the startup animation rules in `App.tsx` as they are.
- Message threads (`thread.message === true`) stay out of the Work list, as
  they are now. The Feed's messages list, `FeedMessages`, moves into the
  Briefs pane under the decision cards.

## 4. Look (D3)

Override tokens in **hud3 only** (`hud3.css`, scoped to the hud3 root or
`:root` in the hud3 bundle). Do **not** edit `hud/src/theme.css`, which is
v2's file and frozen (`scripts/v2_freeze_report.py --check` must still pass).

Starting values, taken from the mockup:

| Token | Today (theme.css) | hud3 rework |
|---|---|---|
| window base / `--bg-0` | `#0a1116` | `#020509` |
| `--glass-pane` | `rgba(11,19,25,.50)` | `rgba(7,11,15,.86)` |
| pane rim | — | `rgba(255,255,255,.11)`; strong rim `.20` |
| `--text` | `#eaf2f6` | `#e4e9ec` |
| `--text-2` | `#c4d0d8` | `#c3cdd2` |
| `--text-muted` | `#b0bfc8` | `#8a9aa2` |
| aurora washes | as today | about 40% of today's opacity |

Rules kept from `AGENTS.md`: the cyan accent is the default, amber always
means pending and red always means error, and the owner's appearance settings
can still recolour the accent and the aurora (`installAppearance`). The
darker base must not stop them working. Check text contrast at least
4.5:1 on panes, including `--text-muted`. Run the `web-ui-audit` skill on the
built window at 1280×800 and 1920×1080.

## 5. Packages

Each package is its own PR, with a version bump in `jarvis/__init__.py` and
the version at the end of the commit subject (`AGENTS.md`, versioning).
Order: P0 and P1 first; P2; then P3, P5 and P7 in parallel; P4 after P3;
P6 after P5.

**Build order used (2026-12-01).** To keep parallel builders on separate
files, the eight packages ship as six PRs: **F1** = P0 + P1 (the look and
the orb); **B1** = the read routes of P3, P5 and P7; **F2** = P2 (the shell,
with empty `WorkView`, `VaultView` and `SkillsView` slots); **B2** = the
write routes of P4 and P6; **F3** = the P3 and P4 frontend; and **F4** = the
P5, P6 and P7 frontend. F1 and B1 run in parallel, then F2 and B2, then F3
and F4. The lead does each PR's version bump at merge time.

### P0: darker tokens

- `hud3/src/hud3.css` gets the token overrides from §4. Restyle the existing
  panels with them and change nothing else.
- Tests: the existing hud3 vitest suite still passes. Add one test that reads
  the computed `--text` and checks it isn't `#ffffff` or `rgb(255, 255, 255)`.

### P1: rust-anim orb (D4, D9)

- Vendor rust-anim's built files into `hud3/src/vendor/rust-anim/`:
  `pkg/rust_anim.js`, `pkg/rust_anim_bg.wasm`, `js/rust-anim.js` and
  `js/presets.js`, with its MIT licence. rust-anim has no commits yet, so
  record each file's SHA-256 in `hud3/src/vendor/rust-anim/SOURCE.md`, along
  with the steps to rebuild it (`npm run build`, which uses wasm-pack). The
  owner will give the team the project's location.
- Let Vite emit the `.wasm` as an asset (import it with `?url` and pass it to
  `loadRustAnim(url)`). It is served from `'self'`. Nothing is fetched from a
  CDN.
- Add `'wasm-unsafe-eval'` to `script-src` in `jarvis/v3/hud.py` `CSP`, and
  only there. The phone's CSP (`jarvis/v3/phone.py`) does not change, and the
  phone page keeps no orb. Update any test that pins the CSP string.
- Replace `hud3/src/Orb.tsx` with a wrapper around `<rust-anim name="orb">`.
  Measured settings that read well at small sizes: `scale 1.35`,
  `particle-size 1.7`, `brightness 1.4`, `wander 0`, `interact 0`.
  `color-a` is a pale tint of the accent, `color-b` is `--accent`, read
  from computed style and updated when appearance changes. Top-bar size is
  about 56 px.
- Thinking indicator (owner tweak, 2026-12-01): in `ChatPanel`, while
  `isActive(chat.state)` and no draft text has streamed yet, show a **~30 px**
  orb (25% smaller than first drawn; `speed 2`, `turbulence 3`) and
  "Thinking…" where the reply will appear. While it thinks, the orb **cycles
  through different movements**: it triggers rust-anim effects in turn
  (`swirl`, `wave`, `scan`, `pulse`), one every ~1.6 s. When the turn ends, or
  the draft starts streaming, it plays **`implode`** once, then disappears
  after ~700 ms. The existing "Jarvis is working…" line and Stop button stay.
  Under `prefers-reduced-motion` there is no cycling and no implode, and it
  disappears at once.
- Keep rust-anim's own behaviour: it pauses off-screen and in hidden tabs,
  goes calm under `prefers-reduced-motion`, and recovers from WebGL context
  loss. If WebGL2 or wasm is unavailable, fall back to the current canvas
  `Orb`, with no error shown.
- `hud3/boundary.ts` must accept the vendor folder (it's under `hud3/`).
- Tests: in jsdom, the wrapper renders without WebGL and uses the fallback.
  The thinking orb shows only while the turn is active with no draft. A
  headless browser check of the built window loads the wasm with no CSP
  violation (the window equivalent of v2's `watch_csp`).

### P2: shell, tabs and right column

- New `App.tsx` layout as in §3: tabs, the Needs you count, the Voice
  popover, and Cron as a tab. Remove the rail and the Vault and Skills
  placeholders.
- `FeedPanel` becomes the Briefs pane, holding its decision cards and
  `FeedMessages`. `ChatPanel` sits below it.
- The selected tab and thread are kept in `sessionStorage` (wrapped in
  `try`/`catch`), so a reload keeps the view.
- Tests: tab switching, the Needs you count (waiting threads plus open
  decision briefs), the Voice popover opening and closing with Escape, and
  the existing panel tests moved to the new places.

### P3: Work list and thread detail (read)

- Daemon route **`POST /v3/owner/work/show`**, body `{thread_id}`,
  window-only (put it in `windowPaths`, never `paths`, so the phone never
  gets it). The handler:
  - refuses an unknown body shape (400) and a thread missing from the ledger
    (404);
  - calls `WorkService.show(thread_id, messages=6)`;
  - returns `{status, waiting_on_owner, pending_requests, provider, model,
    run_count, settled_at, branch, started_at, title, project, drive,
    messages: [{role, text}]}`, where each message text is capped (4 KB) and
    stripped of invisible and bidi-control characters;
  - turns `T3Error` and `WorkError` into a 503 or 502 with a plain message.
    Never echo CLI output.
- The T3 CLI call can take seconds. Give it its own short deadline, so a slow
  T3 can't hold the owner listener's request thread for the CLI's full 60 s.
- Frontend: `WorkList` (grouped Needs you, Running, Done today, using the
  existing `statusLabel` categories) and `ThreadDetail`. Poll the selected
  thread every 5 s while it's visible, abort on switch, and never poll more
  than one thread at a time. Message text is **untrusted**: render it as
  plain text with no HTML and no markdown links.
- Tests (Python, `tests/v3/`): shape checks, unknown thread, message caps,
  invisible-character stripping, a drive thread's grant code staying blanked,
  and the route missing from the phone listener. Tests (vitest): grouping,
  selection, polling stopping on switch, and the "T3 is asking (n)" line.

### P4: reply box (D5)

- Daemon route **`POST /v3/owner/work/send`**, body `{thread_id, text}`,
  window-only. It calls `WorkService.send(thread_id, text)` with no guard.
  - Refuse empty or whitespace-only text, text over 8 KB, and threads not
    in the ledger.
  - Refuse **drive threads** (`thread.drive`) and **message threads**
    (`thread.message`): drive threads carry a grant code, and message threads
    are answered in T3.
  - The response is `{status}` from the returned `Run`.
- This route must be **unreachable by agents**. It is an owner route (owner
  identity check, the exact owner listener and Origin) and not on the phone.
  No tool, chat path or MCP server calls it. Add it to whatever test lists
  owner-only routes (see `docs/notes/control-plane.md`).
- Frontend: the reply box sits at the bottom of the detail panel and is
  hidden for drive and message threads. Enter sends and Shift+Enter adds a
  line. After sending, show "Sent, queued as the next turn" and refresh the
  detail panel.
- Tests: each refusal, an agent-side call refused, the phone path absent, and
  a mutation check (deleting the drive refusal must fail a test). Review this
  package with the `policy-change-review` skill, because it adds a way to
  start T3 work without a card.

### P5: Vault view (read)

- **`GET /v3/owner/vault`**, window-only, returns `{entries: [{ref, kind,
  name, description, updated, status, readable}]}` from `Vault.entries()`.
  Unreadable rows come back as `readable: false` with no other fields. The
  root entries `USER` (shown as "About you") and `commitments` are included.
- **`POST /v3/owner/vault/read`**, body `{ref}`, returns `{ref, kind, name,
  description, source, updated, status, replaced_by, body, revision}`, where
  `revision` is a hex SHA-256 of `Entry.revision` and never the raw bytes.
  No internal path (store root, data dir) appears in any error; the
  owner's own content is returned verbatim, paths included, because the
  HUD saves bodies it read (lead decision, B1 review 1).
- Frontend: a kinds sidebar with counts, a list with client-side search over
  name and description, and the entry detail. The body is rendered as plain
  text (keeping line breaks), never as HTML.
- Tests: list shape, an unreadable entry, an unknown ref (404), no `/` path
  or home directory in any response, and the routes missing from the phone.

### P6: Vault edit and archive (D6)

- **`POST /v3/owner/vault/edit`**, body `{ref, revision, body}`. The handler
  reads the entry, checks the hex revision against it (409 "Memory changed,
  reload" on mismatch), then calls `Vault.patch(name, old=<current body>,
  new=body, reads={location: entry.revision}, expected=(location,
  entry.revision))`. Body only: description and name are not editable in this
  rework.
- **`POST /v3/owner/vault/archive`**, body `{ref, revision, replaced_by?}`,
  calls `Vault.archive(name, replaced_by, expected=(location,
  entry.revision))`. Root entries are refused, both by the vault and in the
  UI (no button).
- The vault's content scanner still runs on owner edits. When it blocks
  text, return its rule name (for example "Memory scanner blocked content")
  and keep the owner's draft in the editor.
- Writes are owner-only and window-only. They are never on the phone and
  never reachable by an agent, the same as P4. No new MCP or tool path.
- Frontend: Edit swaps the body for a textarea with Save and Cancel. Archive
  asks for confirmation in the panel, with an optional "replaced by" picker
  listing active entries of the same kind.
- Tests: an edit round trip, a stale revision giving 409, a scanner block
  keeping the draft, archiving a root entry refused, archive with a
  replacement, and mutation checks on the revision check. Review with the
  `adversarial-boundary-review` skill (ref normalization, failure-path data
  loss, error-path leaks).

### P7: Skills view (read)

- **`GET /v3/owner/skills`**, window-only, returns `{skills: [{name,
  description, uses, last_used, status}]}` from the skill store's records,
  its usage file and the curator's status (active, stale, pinned, locked).
- **`POST /v3/owner/skills/read`**, body `{name}`, returns the skill's
  `SKILL.md` text (already capped at 24 KB by the store), rendered as plain
  text. No other files and no paths.
- Frontend: a list sorted by use count, with a bar scaled to the highest
  count, and the skill text on selection.
- Tests: shape, an unknown name (404), credential-named skills never listed
  (the store's `is_credential_name` rule), and the routes missing from the
  phone.

## 6. CSP for the orb: decided

- **D9 (owner, 2026-12-01):** wasm is allowed in the v3 window. P1 adds
  `'wasm-unsafe-eval'` to the v3 window's `script-src` only, as v2's HUD
  already does for tree-sitter (ED-5). The wasm is served from the HUD
  itself, never from a CDN. The phone's CSP does not change.

## 7. Working rules for the team

- Read `AGENTS.md` first. Its public-repo rules apply to every commit, PR
  text and test fixture: fake data only, no machine details.
- v2 is frozen. Do not edit `hud/` or `jarvis/v2/`, except the shared gate
  files, and only if a package truly needs that (none here should).
- New routes go in `jarvis/v3/owner_routes.py` `ROUTES`, following the
  existing `Route(..., with_work=True)` pattern. Add a `with_vault` and a
  `with_skills` dependency in the same way, and don't import stores at module
  level.
- Tests use temporary HOME and config, fake T3 clients (`WorkService(t3=…)`),
  temporary vault and skill-store roots, and ephemeral ports. Never touch the
  live daemon or the owner's real state. Cap every test or build run with
  `systemd-run --user --scope -q -p MemoryMax=3G -p MemorySwapMax=0`.
- Suites: `npm test` in `hud3/`, then the `tests/v3/` checks that touch
  owner routes, work, the vault and skills, then the integration sweep. Read
  the actual summaries.
- Every PR gets an independent review before merging. P4 and P6 add owner
  write paths, so their review uses the boundary-review skills named above.
- Installing the built HUD or restarting the daemon is the owner's call each
  time. Merged is not the same as live.
