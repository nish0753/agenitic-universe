# AI usage log (running) — source for AI_USAGE.md

Three AI tools are used on this project:

- **Design chat** — Claude, a separate design conversation.
- **Claude Code** — Claude Code in VS Code (model: Claude Opus 5.5), which writes the
  docs and code in this repo.
- **Copilot** — GitHub Copilot in VS Code, used in place of Claude Code when a Claude
  usage limit was hit mid-session, working to the same pre-flight.

Entries are grouped by source. "Arbitration" means I chose between options or overruled
a tool.

## 2026-12-09 — Session 0: kickoff and docs

### My own decisions and arbitration
- Chose Assignment B.
- Architecture calls: single process; SQLite WAL + `synchronous=FULL`; DB-backed state
  machine over Temporal; claim serially / dial concurrently; sim-time-only persistence;
  no stored counters; derived `request_id`; the five attempt statuses; lead lifecycle.
- Plan step order, the never-cut list (steps 1–3, 5, 8), and the working protocol
  (pre-flights, one step per session, no later-step code).
- The verified provider facts, from reading `server.py` and probing a running mock.
- Answers to Claude Code's kickoff questions: exit on completion with a conjunctive exit
  condition and a final resolve; atomic CSV at the repo root; `fcntl.flock` accepted with
  my framing of what it guards against; provider-run identifier kept separate from clock
  params, checked mid-run as well, `--reset` manual only; logging fields, no log file,
  `--strict` for dev.
- Arbitration: overruled Claude Code's **quarantine** proposal for provider rejections
  (too blunt; most rejection kinds are transient) and corrected its premise that every
  409/422/429 is a violation. Policy: no quarantine state, no fourth CSV value,
  `unknown_lead` aborts, rejections kept out of the stall watchdog.
- Arbitration: replaced Claude Code's "404 counts only after a response or 10 s" default
  and its 100 ms dispatcher + separate resolver cadence.
- Told Claude Code to use my `project-context` templates instead of spec/plan file names.
- Verification pass on the docs: flagged the `CLAUDE.md` "forward-only" contradiction,
  required the "never add a try counter to `request_id`" anti-rule, moved logging,
  `--strict` and the stall watchdog into step 3, and asked for this log's re-attribution.

### Design chat (Claude, desktop)
- The `http_status` + re-POST-same-key resolution rule for an ambiguous attempt, and the
  argument that the real ambiguity window is "sent but not yet parsed".
- Measuring the quiet period from `dialed_at_sim` rather than from recovery start.
- Loop cadence numbers: one loop at 0.1 real s, resolver throttled to 0.5 real s, single
  `asyncio.Lock`, lost-webhook sweep at 8 sim min; the call-duration timing analysis.
- The per-kind rejection-correction table (using the provider's `detail` as ground truth).
- The stall-watchdog formulation (`effective_open(max(ready_at, sim_now)) ≤ sim_now`,
  quiet overnight).
- The split between `attempts_used` (R4) and `accepted_attempts` (CSV).

### Claude Code (this tool)
- Re-verified the kickoff facts against `server.py` and the fixtures (15 shared acme
  phones; no cross-tenant phones).
- Raised the 404-trust gap (client timeout / crash while the POST is unparsed → slot
  freed → late call creates a 429/409), which prompted the resolution rule above.
- Proposed `fcntl.flock` instead of a heartbeat lease (accepted); storing the provider's
  `real_epoch` as a run identifier (accepted); exit-on-done and the CSV location
  (accepted); transition-only logging (accepted). Proposed quarantine (rejected, above).
- Found the two rejection body shapes (`reject()` vs `HTTPException`).
- Drafted all of `docs/context/*` and `CLAUDE.md`; added the partial unique indexes as
  structural guards, re-arming `not_placed` rows with the same `request_id`, the
  `dnd_phones` fact table, the rule→enforcement map, and the crash-annotated dial path.
- Declined to start step 4 before steps 1–3 (plan forbids reordering).

## 2026-12-09 — Session 1: step 1 (pure domain)

### My own decisions and arbitration
- Approved step 1 and each of its 8 modules individually.
- `RetryPolicy` docstring: required it to state that keys are bare `CallStatus` values and
  that the loader strips `_minutes`; moved the literal-`campaigns.json` 60/60/15 check to
  step 2's loader test.
- Unrecognised call result: confirmed the closed disposition vocabulary from the source
  (`server.py:186`, six seeds enumerated) and overruled Claude Code's "raise" proposal:
  2xx, ERROR, counter, store raw, lead → `completed`, `--strict` aborts.

### Design chat (Claude, desktop)
- None this session.

### Claude Code (this tool)
- Wrote all of `solution/domain/*` and `solution/tests/*` (103 tests), `pytest.ini`,
  created `.venv`.
- Design choices it made: `startable_interval` as the single window rule; no use of
  provider grace; 8-day search horizon; `CallResult` value object; precedence expressed
  as check order in `on_result`; `Gate` enum doubling as `blocked_by` keys; gate order;
  allow-list (not deny-list) purity test, verified by injecting a forbidden import.
- Proposed raising on an unrecognised disposition (rejected, above).

## 2026-12-09 — Session 2: step 2 design discussion (no code)

### My own decisions and arbitration
- Asked for a full design discussion before step 2's pre-flight.
- Approved D1–D8. Corrected D2's rationale after checking 4000 timestamps: text order
  matches time order; the real bug is equality (two spellings of a zero-microsecond
  instant), so the helper must format query parameters too; asked for a `<=`-at-exact-
  instant test.
- D3: required journal rows in the same transaction as their state change; added three
  kinds (`ambiguous_resolved`, `lost_webhook_recovered`, `recovery_pass`).
- D6: confirmed `server.py:261` loads `campaigns.json` once; added the "our-side rule
  changes must narrow, never widen" caveat.
- D8: required `tzdata` in `requirements.txt`.
- Verified D5's CHECK rejects `:retry2`, a zero-padded `attempt_no`, and a random uuid.

### Design chat (Claude, desktop)
- Not recorded for this session — to confirm whether any of the above checks were run there.

### Claude Code (this tool)
- Checked fixtures (all phones canonical, no duplicate ids/phones, uniform headers) and
  `git check-ignore`: found that a `*.db` name leaves `-wal`/`-shm`/lock files un-ignored
  → proposed `data/dispatcher.sqlite` (D1).
- Proposed D2 (with an incorrect "ordering" rationale, corrected by me), D3 (journal
  replacing in-memory counters and `webhook_log`), D4, D5, D6, D7, D8.
- Updated `docs/context/*`, `CLAUDE.md` with the decisions.

## 2026-12-09 — Session 3: step 2 (storage, loader, queries)

### My own decisions and arbitration
- Required module-by-module building with a go-ahead each time (6 modules).

### Design chat (Claude, desktop)
- None recorded this session.

### Claude Code (this tool)
- Wrote `solution/config.py`, `solution/store/{times,db,loader,queries}.py`, five test
  files (66 new tests, 169 total), appended `tzdata` to `requirements.txt`.
- Its own bugs caught by the tests before reporting: schema split on `;` broke on a SQL
  comment (switched to `executescript`, added an atomicity test); an interrupted-load test
  that passed without exercising the transaction; a tenant-count test that picked the
  same leads twice (the one-live-per-lead index caught it).
- Choices it made: no `STRICT` tables (portability), `typeof` CHECK instead; SQL status
  sets generated from domain enums; a lead-count cross-check in the loader;
  `test_hand_built_test_rules_mirror_the_real_file` to stop test rules drifting.
- (User, after step 2) Independently verified step 2 with 24 checks of their own; added
  `claimable_leads` + `leads_claimable` index (measured 4.7 ms/tick for 200 views) and
  journal append-only triggers to step 3's scope.

## 2026-12-09 — Session 4: step 3 design discussion (no code)

### My own decisions and arbitration
- Approved D1–D8 with notes: SQL narrowing is a pre-filter, never the authority; D2's
  invariant as a schema rule — designed and verified `one_not_placed_per_lead`; CSV
  atomic first time (not a plan change); step 3 must classify 4xx so `--strict` has
  something to act on (correction stays step 4); D5 framed as legibility, not removing
  `rm -rf data/`; counter exception written as a rule; asked for the raw-bytes HMAC test;
  chose the 3a/3b split line proposed by Claude Code over one I had floated and withdrawn.
- Verified `check_same_thread` default and httpx 0.29's ASGITransport/MockTransport.

### Design chat (Claude, desktop)
- Not recorded for this session (to confirm).

### Claude Code (this tool)
- Proposed extending `claimable_leads` with open-campaign / free-tenant filters and no
  LIMIT (head-of-line blocking argument); priority CASE generated from the domain;
  re-arm numbering; async-def/thread gotcha; in-loop ASGI tests; the 3a/3b split.

## 2026-12-09 — Session 5: step 3a, modules 1–2

### Claude Code (this tool)
- Module 1: schema v2 (`leads_claimable`, user-designed `one_not_placed_per_lead`,
  journal triggers), 6 tests.
- Module 2: `claimable_leads`, `next_attempt_no`, `tenant_inflight_counts`; generated
  `PRIORITY_SQL`/`DIALABLE_SQL` from the domain. Mutation-tested the ORDER BY three ways;
  found (a) a genuine test gap (tie-break indistinguishable on fixture ids → crafted-id
  test) and (b) its own tooling error: a stale `.pyc` after restoring a mutated file made
  correct code appear broken; diagnosed via SQL trace, fixed with `-B` and cache clearing.

## 2026-12-09 — Session 5 (cont.): step 3a, modules 3–12

### My own decisions and arbitration
- "yes build all": approved building modules 3–12 without per-module stops, ending at
  the 3a done-test and stopping before 3b.
- Earlier in the session: the unrecognised-result policy (2xx, ERROR, store raw,
  `completed`, abort only under `--strict`) — implemented in `apply_result`/webhook.

### Design chat (Claude, desktop)
- Not recorded for this session (to confirm).

### Claude Code (this tool)
- Generated: `store.writes`, `provider/` (outcomes, signature, client), `runtime/`
  (log, context, webhook + `/status`, dispatcher, output, progress + watchdog),
  `main.py`, `tools/compare.py`, `tests/fake_provider.py` and tests (266 passing).
- Decided (flagged for review): `blocked_by` as a progress-time snapshot rather than a
  counter; self-bound webhook socket; fake provider written independently of
  `solution.domain` with zero grace so the end-to-end test is not tautological.
- Caught its own errors: `apply_result` read the phone from the attempt row (fixed to
  JOIN `leads`, the authority); a wrong column name in the CSV query; a test drain loop
  that spun forever on finished tasks; a placeholder `or True` assertion removed after
  verifying the run's real numbers.
- Rejected: a timing-gate-only mutation as evidence (the SQL pre-filter masks it);
  replaced by mutating the rule itself.

## 2026-12-09 — Session 6: step 3b (live run)

### My own decisions and arbitration
- Approved the 3b run after reviewing the pre-flight.

### Design chat (Claude, desktop)
- Not recorded for this session (to confirm).

### Claude Code (this tool)
- Ran mock (`--failure-scale 0`) + dispatcher + compare: 407 calls, 0 violations,
  0 mismatches, concurrency 4/3, exit 0. No code changed. Corrected its own earlier
  caveat after rereading `server.py`: every injected failure (incl. lost webhooks)
  scales with `failure_scale`, so none occur at 0.

## 2026-12-09 — Session 7: step 4 (chaos)

### My own decisions and arbitration
- Rulings: in-flight request_id set; corrections offline-tested with a next-tick
  no-resend check each; lookup by request_id except GET /v1/calls/{sid} for the phone
  holder; stuck live-row ERROR at 30 real s, once per attempt.
- Caught two bugs before code: re-POST gate must ignore the row's own hold (calling
  first_blocking_gate would always return LEAD_LIVE); DND fan-out must run whenever the
  phone is DND, not only when newly DND, and dnd_violation must fan out.
- "finish all the modules in step 4": modules 5-7 and the done-test without stops.

### Design chat (Claude, desktop)
- Not recorded for this session (to confirm).

### Claude Code (this tool)
- Generated: resolve writes, repost gate, resolver + sweeper, corrections, health
  monitor, loop wiring, fake-provider chaos, tests (321 passing); ran live done-test on
  seeds 7 and 42.

## 2026-12-09 — Session 8: step 5 (crash recovery), live done-test

### My own decisions and arbitration
- Approved the live 3× `kill -9` + plain-restart test after Modules 1–3 passed
  targeted and offline tests.

### Claude Code (this tool)
- Started the mock at `--failure-scale 1`, reset the DB, and ran 3 mid-run
  `kill -9` cycles followed by plain restarts.
- Startup recovery resolved surviving in-flight state without minting new request IDs.
- Final plain restart completed with exit 0 and 200 CSV rows.
- Verified `python -m solution.tools.compare`: 200 leads, 0 mismatches.
- Verified `/admin/report`: 407 calls, 0 violations, 0 mismatches, 14 ambiguous
  resolutions, 18 lost-webhook recoveries. Final lead states were 139 completed,
  60 exhausted, and 1 dnd_blocked.
- Stopped the mock after verification.

## 2026-12-09 — Session 8: step 5 (crash recovery), modules 1–3

### My own decisions and arbitration
- Approved Module 1 process locking, Module 2 startup recovery, and Module 3 reset
  handling before implementation. The live kill -9 done-test remains separate from
  these code modules.

### Claude Code (this tool)
- Added `solution/runtime/process_lock.py` with POSIX `flock`; integrated the lock and
  startup `resolve_and_sweep()` pass in `solution/main.py`; added `recovery_pass`
  journalling in `solution/runtime/resolver.py`.
- Added `--reset` and `reset_dispatch_state()` for the DB, SQLite sidecars, final CSV,
  and CSV temp file.
- Added focused lock, startup-recovery, reset, and CLI tests.
- Result: targeted crash-recovery tests passed, and the complete offline
  `pytest -q` suite passed. Live 3× `kill -9` recovery testing is still pending.
- Extended the user's catch 1 (ATTEMPTS also blocks on the final attempt) and catch 2
  (a lead skipped by fan-out whose live row ends not_placed would never settle).
- Flagged deviations from architecture.md (tenant hold, forced-final, window
  disagreement fallback) rather than silently following or changing the doc.
- Own errors caught: a sloppy first patch to writes.py (rewritten cleanly); a muddled
  DND test that didn't test the change (rewritten); test setups with wrong claim order
  or clock timing.

## 2026-12-09 — Session 9: step 6 (edge rules)

### My own decisions and arbitration
- Approved focused verification of global DND fan-out, callback-on-final-attempt,
  final-state precedence, and three live chaos seeds.

### Claude Code (this tool)
- Existing tests already proved DND fan-out with a live shared-phone lead, final-attempt
  `callback_requested` becomes exhausted and blocks another claim, and
  `completed > exhausted > dnd_blocked`. No code changes were needed.
- Focused test groups passed: DND (24), callback + transitions (29), precedence +
  output (52). Full `.venv/bin/pytest -q`: 326 passed.
- Live runs, `--failure-scale 1`, speed 600: seed 7 (407 calls), seed 42 (408 calls),
  seed 11 (409 calls). Every provider report had 0 violations, 0 active calls at
  completion, max concurrency acme 4 / zen 3; every compare checked 200 leads with
  0 mismatches. Lost webhooks recovered: 16 / 14 / 15 respectively.
- Seed 42 callback lateness max was 875.6 simulated minutes; this is reported, not a
  violation criterion. All three mock providers were stopped after verification.

## 2026-12-09 — Session 10: step 7 (output polish)

### My own decisions and arbitration
- Confirmed `README.md` must remain unchanged; allowed run commands already live in
  `docs/context/code-standards.md`.

### Claude Code (this tool)
- Verified the existing atomic final CSV implementation and tests (3 passed).
- Added a regression test that `GET /status` returns the same snapshot as the progress
  builder; added an assertion that `run_complete.journal` matches the DB-derived
  `journal_counts`. Focused status/progress and summary/output tests passed.
- Full `.venv/bin/pytest -q`: 327 passed.
- Live clean run (`--failure-scale 0`, seed 7, speed 600): `/status` responded during
  dispatch; run exited 0 with 200 CSV rows. Compare reported 407 calls, 0 violations,
  0 mismatches, max concurrency acme 4 / zen 3; final states 139 completed,
  60 exhausted, 1 dnd_blocked. Mock stopped after validation.

## 2026-12-09 — Session 11: output and startup polish follow-up

### User decisions
- Requested four focused fixes and prohibited edits to provided files.

### Claude Code (this tool)
- Made final CSV output create missing parent directories and added a nested-directory
  regression test.
- Corrected startup-order documentation; added `skip_initial_resolve` so the production
  entry point avoids an immediate redundant pass after `startup_recovery`, while direct
  `run_loop` callers preserve first-tick resolution.
- Added a fatal startup guard/log when the webhook server task exits before starting.
- Focused output/main tests passed; `.venv/bin/pytest -q`: 331 passed. No provided
  assignment files or README were changed.

## 2026-12-10 — Session 12: guarded `--reset`

### User decisions
- Requested a black-box reset guard using `GET /v1/clock`; production must not call
  `/admin/*`, and tests must remain offline.

### Claude Code (this tool)
- Added `_stored_provider_run_id()` using a read-only SQLite URI; missing, corrupt, and
  old-schema databases return no stored run ID and remain resettable.
- `--reset` now queries the provider clock before deletion when a stored ID exists,
  refuses same-run resets, preserves state on provider clock errors, and closes the
  preflight client in `finally`.
- Added offline tests for same-run refusal/state preservation, new-run reset, and both
  provider error classes. Existing corrupt-file reset test still passes.
- `.venv/bin/pytest -q`: 335 collected, all passed. No provided files were changed.

## 2026-12-10 — Session 13: full test rerun

### User request
- Asked to retest all test sections and confirm whether every case passes.

### Claude Code (this tool)
- Reran `.venv/bin/pytest -q` and collected the suite count independently.
- Result: 335 tests collected; all passed. No code changes.
