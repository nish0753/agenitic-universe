# Progress Tracker

> Role: the **plan** — *when* things get built. Tick a step only after its done-test
> passes. Update this file after every meaningful implementation change.

## Current Phase

- Step 7 complete (output polish): 331 offline tests pass; live clean run produced
  200 CSV rows, `/status` responded mid-run, and compare reported 0 violations and
  0 mismatches.

## Current Goal

- Start Step 8 submission and AI usage documentation.

## Plan

One step per session. Pre-flight before each step (see `ai-workflow-rules.md`).
Never cut: steps **1, 2, 3, 5, 8**.

- [x] **0. Decisions recorded** — done when: docs approved.
- [x] **1. Pure domain** (`solution/domain/`): clock arithmetic, window maths incl.
  campaign ∩ regulatory and `effective_open`, next-eligible time, priority key,
  result → lead transition, final-state precedence, gate predicate returning
  `blocked_by`; plus `pytest.ini` so `pytest` from the repo root finds `solution/tests`.
  — done when: `pytest` green, no network, no mock; includes a synthetic test where
  the regulatory window binds.
  *Cut first:* nothing; trim exotic window cases (multi-day gaps beyond a weekend) last.
- [x] **2. SQLite schema + idempotent fixture loader + read queries** (`solution/config.py`,
  `solution/store/`): schema per `architecture.md` (incl. `journal`, request_id CHECK),
  `transaction()` helper, `store.times`, fixtures hash, and the read side of the gates:
  `attempts_used`, `accepted_attempts`, `build_lead_view` (D7: moved from step 3).
  — done when: 200 leads loaded; running the loader again inserts 0 rows; partial
  unique indexes exist; the loader's test feeds the literal `campaigns.json` dict and
  asserts `RetryPolicy.minutes_after` gives 60 / 60 / 15 for no_answer / busy / failed
  (catches passing the `_minutes` keys through unchanged).
  Also: a zero-microsecond `ready_at` is selected by `<=` at exactly that instant;
  reopen keeps data; pragmas read back `wal` / `2`; partial unique index blocks a second
  live attempt on a shared phone and allows it after `ended`; CHECK rejects `:retry2`;
  changed fixtures refused; a lead with one `ended` + one `unknown` row has
  `attempts_used = 2`, `accepted_attempts = 1`.
  *Cut first:* the fixtures-hash check (keep the provider-run check planned for step 4/5).
- [x] **3. Happy path** — split into **3a** (everything verifiable offline; done when
  `pytest` green) and **3b** (live run; the done-test below). Contents: gates → fence → dial → webhook receiver (HMAC, idempotent) →
  lead transitions → CSV; **plus `solution/tools/compare.py`**, **structured JSON
  logging** (`sim_now`, `request_id`, `campaign_id`, `lead_id`, transition-only, progress
  line with `blocked_by` counts), **`--strict`** (classify rejections by body `error`;
  abort with request, response, derived counts and lead row on the first violation-class
  one), and the **stall watchdog**. Plus, from the step 2 review (measured):
  `claimable_leads(conn, now, …)` narrowing candidates in SQL (state, `ready_at <= now`
  via `to_db`, priority order) so views are built only for candidates — building all 200
  views is 23.6 µs × 200 = 4.7 ms per tick; index `leads_claimable (state, ready_at_sim)`
  with a `SCHEMA_VERSION` bump; `BEFORE UPDATE`/`BEFORE DELETE` triggers making
  `journal` append-only in the database. Also (step 3 design, D1–D8): open-campaign and
  free-tenant pre-filter with no LIMIT; `one_not_placed_per_lead` index + re-arm
  numbering; atomic CSV writer (temp + `os.replace`); rejection *classification* (row
  `not_placed`, ERROR, `rejection` journal row, `--strict` abort) — per-kind *correction*
  stays in step 4; 503 → `not_placed`, 504/timeout → `unknown` (resolver in step 4);
  **startup** provider-run check brought forward from step 4 (mid-run check stays in 4);
  `webhook_secret` loaded.
  — done when: mock at `--failure-scale 0`: `violation_count 0`, compare reports 0 mismatches.
  *Cut first:* compare's pretty output (keep exit code + counts); the watchdog's
  `blocked_by` detail (keep the ERROR).
- [x] **4. Chaos**: 503, ambiguous 504 + resolution rule, duplicate webhooks, lost
  webhooks (sweeper), **mid-run** provider-restart check, rejection correction table (normal mode:
  correct and continue).
  — done when: `--failure-scale 1`: 0 violations, CSV matches; fake-provider unit tests
  cover every resolve branch.
  *Cut first:* mid-run provider-restart check, then duplicate-
  webhook tests beyond one per path. The resolver itself is never cut (step 5 needs it).
- [x] **5. Crash recovery**: `flock`, startup = first resolver pass, `--reset`.
  — done when: 3× `kill -9` mid-run + plain restart: 0 violations, no lost leads, CSV matches.
  *Cut first:* nothing; the holder-PID message on lock failure.
- [x] **6. Edge rules**: global DND fan-out, callback-on-final-attempt, precedence.
  — done when: 3 different provider seeds: CSV matches, 0 violations; synthetic tests
  for DND fan-out with a live call on the shared phone.
  *Cut first:* the third seed run.
- [x] **7. Output polish**: atomic `final_state.csv` writer, `/status` endpoint (same
  payload as progress line), journal-derived exit summary, and verified clean-run
  instructions in `docs/context/code-standards.md`. `README.md` left unchanged per user.
  — done when: clean clone → one command → CSV + summary; `curl /status` works mid-run.
  *Cut first:* the event-driven wake stretch, then `/status` (the progress line carries
  the same payload).
- [ ] **8. `SUBMISSION.md` (state diagrams from `architecture.md`) + `AI_USAGE.md`**
  (from `notes/ai_log.md`). — done when: both complete and honest; exact CSV path stated.

**Why step 5 follows step 4:** crash recovery and 504 resolution are the same problem —
"was this `request_id` placed?" — so step 5 reuses step 4's resolver at startup instead
of writing a second recovery path.

**Why the compare script is in step 3, not at the end:** it is the done-test for steps
3–6 and will be run dozens of times; building it last would mean flying blind for four steps.

## Completed

- **Step 0** — docs approved after three revision rounds (2026-12-09).
- **Step 1** — `solution/domain/` (2026-12-09): `models` (statuses, rule objects,
  `CallResult`), `clock` (sim time from provider params; run id kept separate),
  `windows` (`startable_interval`, `can_start`, `effective_open`), `scheduling`
  (`ready_at_after`, `priority_key`, `next_dialable_at`), `transitions` (`on_result`
  with precedence-by-order and the dead-code unrecognised-result guard, `on_phone_dnd`),
  `gates` (`Gate`, `LeadView`, `first_blocking_gate`). Done-test: `pytest` → 103 passed,
  offline; purity test verified to fail on an injected `import time, sqlite3`.
- **Step 2** — storage (2026-12-09): `tzdata` appended to `requirements.txt`;
  `solution/config.py` (`load_rules`, `load_leads`, `fixtures_hash`); `solution/store/`:
  `times` (`to_db`/`from_db`), `db` (`connect`, `transaction`, schema v1, `meta_*`),
  `loader` (`load_fixtures`, `FixturesChanged`), `queries` (`attempts_used`,
  `accepted_attempts`, `build_lead_view`, `append_journal`, `journal_counts`).
  Done-test: `pytest` → 169 passed, offline; no `data/` created by tests; only
  `requirements.txt` changed among provided files (one appended line).

- **Step 3a** — offline happy path (2026-12-09): schema v2; `claimable_leads`,
  `next_attempt_no`, `tenant_inflight_counts`; `store.writes` (`claim_attempt` = the
  fence, `record_post_outcome`, `apply_result` + DND fan-out); `provider/` (typed
  outcomes, HMAC, client classifying by body `error`); `runtime/` (`log`, `context`,
  `webhook` + `/status`, `dispatcher`, `output`, `progress` + `StallWatchdog`);
  `main.py`; `tools/compare.py`. Done-test: `pytest` → 266 passed offline, including
  an end-to-end run of the real loop + webhook app against an independent
  `tests/fake_provider.py` (zero-grace checks of all eight violation kinds, manual
  clock): 347 calls over ~22 sim h, 0 violations, max concurrency exactly 4/3, CSV equal
  to the fake's `/admin/leads` derivation. Mutation-checked: zero retry wait →
  `retry_too_early`; immediate callback → `callback_too_early`; all gates off → the
  `one_live_call_per_phone` index raises before any second dial is written.

- **Step 3b** — live run (2026-12-09): mock `--failure-scale 0` (seed 7, 600×), fresh
  DB, `python -m solution.main` → exit 0 in 2 min 26 s real (sim Thu 18:21 → Fri 18:36).
  407 calls, all webhooks applied, 0 rejections; lead states 139 completed / 60
  exhausted / 1 dnd_blocked. `python -m solution.tools.compare` → `violation_count 0`,
  200 leads compared, 0 mismatches, `max_concurrency_seen` acme 4 / zen 3; callback
  lateness p50 0.6 / p90 3.6 / max 11.0 sim min (n=64). No stall or WARNING/ERROR lines.

- **Step 4** — chaos (2026-12-09): `store.writes` resolve writes (adopt active/ended,
  not_placed, mark unknown, prepare_repost) + DND settling on every result and on every
  slot freed as `not_placed`; `domain.gates.repost_blocking_gate` (FINAL/NOT_READY/
  WINDOW/DND only); `runtime/resolver.py` (404-trust rule, in-flight set, sweeper);
  `runtime/corrections.py` (full table, two-phase, unparseable-detail fallback hold);
  `runtime/health.py` (mid-run provider check, stuck-row ERROR once per request_id);
  loop wiring; fake provider chaos modes. Done-test: `pytest` → 321 passed offline incl.
  chaos end-to-end runs (×1 and ×3, four seeds; every injected failure reconciles with
  a resolver outcome). Live, mock default failure scale: seed 7 → 407 calls, 0
  violations, 0 mismatches, 16/16 lost webhooks recovered, 42 duplicates absorbed, 11
  ambiguous resolved; seed 42 → 408 calls, 0 violations, 0 mismatches, 14/14 recovered.
- **Step 5** — crash recovery (2026-12-09): POSIX `flock` process lock, startup resolver
  pass, `recovery_pass` journal rows, and `--reset` cleanup for DB sidecars and output.
  Done-test: `.venv/bin/pytest -q` → 326 passed. Live seed 7, 600×,
  `--failure-scale 1`: 3× `kill -9` mid-run at 4.1s, 12.1s, and 105.1s while dialing,
  followed by plain restarts. Provider/CSV: 407 calls, 200 leads compared,
  0 violations, 0 mismatches; max concurrency acme 4 / zen 3.
  Downtime recovery: 27 webhook `connect_errors`, 19 lost webhooks recovered,
  38 duplicates absorbed. `recovery_pass` confirmed real orphan resolution on each
  restart: active 4 → 4 recovered; active 2 + dialing 2 → adopted_ended 1,
  reposted 1, recovered 2; active 6 + dialing 1 → reposted 1, recovered 6.
  Follow-up safeguard: `--reset` reads the saved run ID read-only and requires a
  different `/v1/clock` run ID before deleting state; clock errors and same-run
  attempts preserve the DB and CSV.
- **Step 6** — edge rules (2026-12-09): verified existing coverage for global DND
  fan-out with a live shared-phone lead, callback on the final allowed attempt, and
  `completed > exhausted > dnd_blocked`; no implementation changes were needed.
  Focused tests passed (DND 24, callback/transition 29, precedence/output 52).
  Full `.venv/bin/pytest -q`: 326 passed. Live at 600× and `--failure-scale 1`:
  seed 7 → 407 calls, 0 violations, 200 leads compared, 0 mismatches,
  max concurrency acme 4 / zen 3, 16 lost webhooks recovered;
  seed 42 → 408 calls, 0 violations, 200 compared, 0 mismatches, concurrency 4/3,
  14 lost recovered (callback lateness max 875.6 sim min);
  seed 11 → 409 calls, 0 violations, 200 compared, 0 mismatches, concurrency 4/3,
  15 lost recovered. Provider reports included no active calls at completion.
- **Step 7** — output polish (2026-12-09): verified the atomic CSV writer and added
  regression coverage for `/status` snapshot parity and the completion event's full
  journal counts. The clean-run commands are already documented in
  `docs/context/code-standards.md`; `README.md` was not modified. Focused output/status/
  summary tests passed; full `.venv/bin/pytest -q`: 331 passed after follow-up polish.
  Follow-up: writer creates missing parent directories; startup docstring order is
  corrected; main skips the redundant post-startup resolver tick while direct loop
  calls retain tick-0 resolution; webhook server startup failure is fatal and logged.
  Live at
  `--failure-scale 0`, seed 7, 600×: `/status` responded while dispatch was active;
  final run exited 0 with 200 rows (139 completed / 60 exhausted / 1 dnd_blocked).
  Compare: 407 calls, 0 violations, 0 mismatches, concurrency acme 4 / zen 3.

## In Progress

- None.

## Next Up

- Step 8: complete `SUBMISSION.md` and `AI_USAGE.md` honestly, including exact CSV path.

## Open Questions

- None.

## Architecture Decisions

- **Single process**, uvicorn + asyncio loop: one `kill -9` recovery path. No horizontal scale.
- **SQLite WAL + `synchronous=FULL`**: clean-clone runnable; WAL survives `kill -9`,
  FULL covers power loss for one fsync per commit.
- **DB-backed state machine, not Temporal**: activities are at-least-once anyway;
  cross-entity constraints fit one table.
- **Claim serially, dial concurrently**: the provider sleeps 2 real s before some 504s.
- **All persisted times are sim time**; clock params fetched fresh every startup,
  never persisted.
- **DB is the only source of truth**; no stored counters.
- **Derived `request_id`** `{campaign}:{lead}:{attempt_no}`; `not_placed` rows are
  re-armed with the same key.
- **404 trust rule** via nullable `http_status`; re-POST same key if gates pass; else
  quiet period of 3 real s measured from `dialed_at_sim`.
- **One control loop** at 0.1 real s; resolver throttled to 0.5 s; one `asyncio.Lock`
  for writes; sweep `active` > 8 sim min.
- **Exit**: all leads final **and** no live attempts; final resolve; atomic CSV; summary
  incl. `provider_violations`; exit 0. Stall watchdog at 5 real s.
- **Two attempt counts**: `attempts_used` (pessimistic, R4) vs `accepted_attempts`
  (`ended` only, CSV). Why: the CSV must be correct even if written before exit.
- **`request_id` never carries a try counter**; `not_placed` rows are re-armed.
- **`fcntl.flock`** process lock (POSIX-only); documented run command is the Python
  process itself.
- **Provider-run identifier** (`real_epoch`) stored in `meta` under a separate name;
  checked at startup and every ~10 real s; mismatch aborts; `--reset` is manual only.
- **Provider rejections** (resolved 2026-12-09): classify by body `error`, not HTTP
  status (only 8 `reject()` kinds record a violation; `unknown_lead`/400s do not and use
  a different body shape). Violation-class → row `not_placed`, ERROR verbatim, local
  correction from `detail` (table in `architecture.md`), no re-send, run continues;
  `--strict` aborts on the first. `unknown_lead` aborts. **No quarantine state, no fourth
  CSV value, no missing rows**; unresolvable leads get best-by-precedence + ERROR + exit
  summary. Rejections never go through the stall watchdog. Why: the violation is already
  permanent, so optimise for diagnosis and damage limitation; most kinds are transient.
- **Unrecognised call result** (2026-12-09): never raise; 2xx, ERROR, counter, store raw
  disposition, lead → `completed`, `--strict` aborts. Why: a raise in the webhook/sweeper
  path hangs the run. Branch is dead code per the verified closed vocabulary
  (`server.py:186`).
- **Step 2 storage decisions** (2026-12-09, D1–D8 approved):
  D1 DB at `data/dispatcher.sqlite` (sidecars + lock gitignored; `*.db` would leak
  `-wal`/`-shm`). D2 fixed-format IST microsecond text for times, helper also formats
  query parameters (reason: equality, not ordering — a bare `isoformat()` parameter makes
  `ready_at <= now` miss an exact match). D3 append-only `journal` replaces `webhook_log`;
  every reported count derived from it; journal row in the same txn as its state change;
  kinds include `ambiguous_resolved`, `lost_webhook_recovered`, `recovery_pass`. D4
  `tenant_id` on attempts only. D5 CHECK enforces derived `request_id`. D6 fixtures hash;
  rules re-read every start; our-side-only rule changes must narrow, never widen. D7
  read queries move into step 2. D8 `ZoneInfo` + `tzdata` in requirements;
  `window_grace_seconds` ignored; one connection on the event loop; `--reset` stays step 5.
- **Step 3 design** (2026-12-09, D1–D8 approved): SQL candidate narrowing is a
  pre-filter, never the authority (gate + re-derived view per claim); no LIMIT. Numbering
  invariant enforced by `one_not_placed_per_lead`. CSV atomic from the first write. Step 3
  classifies rejections and aborts under `--strict`; step 4 adds per-kind corrections.
  Startup provider-run check in step 3 — it buys legibility (one line saying the DB is
  stale), not freedom from `rm -rf data/` until `--reset` (step 5). Counter rule: in
  memory only if never reported as a run total. In-loop ASGI tests, never `TestClient`
  (SQLite thread check). Step 3 split 3a (offline) / 3b (live), nothing renumbered.
- **`dnd_phones` table** added so a DND learned from a `dnd_violation` rejection (with no
  local `dnd` result) has a home; it is a fact, not a counter.
- **Logging**: JSON lines to stdout only; every line has real ts, `sim_now`,
  `campaign_id`, `lead_id`, `request_id` where applicable; `blocked_by` counts only in
  the progress line (every 30 sim min = `/status` payload); violation-class rejections
  at ERROR with bodies; `--strict` aborts on the first.
- **Docs format**: house `project-context` templates in `docs/context/` replace the
  originally requested `spec.md` / `architecture.md` / `plan.md` (overview = spec,
  architecture = architecture, this file = plan).
- **Added sections** beyond the templates: Business Rules, Output Contract, State Tables,
  Core Invariant, Verified Provider Facts, Ambiguities (overview); diagrams, dial path,
  resolution rule, rule map, cadence, startup/exit, kill -9 prose, rejected alternatives
  (architecture); Plan (this file).

## Session Notes

- 2026-12-09: repo cloned; facts in the kickoff prompt re-verified against `server.py`
  and fixtures (15 shared acme phones confirmed; no cross-tenant phones). Raised the
  404-trust gap; resolved by the `http_status` rule. Docs written; no code yet.
- 2026-12-09: rejection policy decided (see Architecture Decisions); open questions
  cleared. User said "proceed with step 4", but steps 1–3 are not built and the plan
  forbids reordering, so the next action is the step 1 pre-flight.
- 2026-12-09: doc verification pass. Moved **structured logging**, **`--strict`** and
  the **stall watchdog** into step 3 (from steps —/4/6): step 3's done-test is
  `violation_count 0`, and a failed gate or a hang in steps 4–5 is undiagnosable
  without them. Split `attempts_used` (R4) from `accepted_attempts` (CSV). Added the
  `not_placed` re-arm exception and the "never add a try counter to `request_id`"
  anti-rule to `CLAUDE.md` and `architecture.md`. Restructured `notes/ai_log.md` by
  source (two AI tools).
- 2026-12-09: step 1 built module by module with a go-ahead per module. Notes for later
  steps: (a) `tests/conftest.py` builds `Rules` by hand to mirror `campaigns.json`;
  step 2's loader test must compare against the literal file. (b) `first_blocking_gate`
  expects the caller to re-derive `LeadView` after each claim in a pass (tenant count).
  (c) `on_result`'s `anomaly` must be acted on in step 3 (2xx, ERROR, counter, raw
  disposition stored, `--strict`). (d) tests run with `.venv/bin/pytest`.
- 2026-12-09: step 2 built module by module. Deviations, all tested: (a) schema created
  with `executescript` (BEGIN/COMMIT inside) because splitting on `;` broke on a comment
  — test proves a failed creation leaves 0 tables; (b) no `STRICT` tables (need SQLite
  3.37+; clean-clone risk on older Linux) — `typeof` CHECK on `attempt_no` instead;
  (c) `build_lead_view` takes no `now` (LeadView has no time field); (d) SQL status sets
  generated from the domain enums (`LIVE_SQL`, `COUNTED_SQL`), one definition. Two of my
  own tests were wrong first time (an interrupt test that never reached the transaction;
  a tenant test that double-picked leads) and were fixed before reporting. Notes for
  step 3: `webhook_secret` not loaded yet; journal rows must be appended inside the same
  `transaction()` as the change; `build_lead_view` must be re-called after each claim.
- 2026-12-09 (step 3a, module 2): mutation-testing pitfall. Restoring a file after an
  equal-length `sed` mutation within the same second left a stale `__pycache__` `.pyc`
  (Python validates by mtime-seconds + size), so the *mutated* query kept running and a
  correct test looked like it failed on correct code. Rule: run mutation checks with
  `python -B` / `PYTHONDONTWRITEBYTECODE=1` and clear `__pycache__` after restoring.
  (Step 1's purity mutation was unaffected: that test parses source text, not bytecode.)
  The exercise also exposed a real test gap: fixture ids can't distinguish the
  campaign/lead tie-break (fb_<ren_<zen_ matches campaign order) — fixed with crafted ids.
- 2026-12-09 (step 3a, modules 3–12): deviations and notes for review.
  `blocked_by` is a snapshot computed at progress time from `first_blocking_gate`
  (not an in-memory counter reset per line) — same information, nothing to go stale.
  `unknown_lead` (and other non-violation 4xx) aborts with `EXIT_FATAL` even without
  `--strict`. The CSV temp file `final_state.csv.tmp` is not covered by `.gitignore`
  (provided file); only a `kill -9` mid-write can leave it. `main` binds the webhook
  socket itself so a busy port is a clean `EXIT_FATAL` (uvicorn would `sys.exit` inside
  its task). No `flock`/`--reset` yet (step 5): a fresh provider run needs `rm -rf data/`.
  Test pitfall: awaiting an already-finished task does not yield, so a
  `while ctx.tasks: await t` drain spins forever (the done-callback never runs) — drain
  with `gather`. `pytest -W error` shows `ResourceWarning`s from test fixtures that don't
  close SQLite connections (hygiene only; `main` closes its own).
  The SQL pre-filter (`ready_at <= now`) masks a gate-only mutation of the timing gate,
  so rule mutations were done in `ready_at_after` instead.
- 2026-12-09 (step 4): deviations from architecture.md, approved-in-flight or flagged:
  tenant_concurrency correction holds the tenant in memory for 15 sim min (doc said no
  state change; needed for "next tick sends nothing"); outside_calling_window with our
  clock believing "open" → fallback hold; concurrent_dial holds every lead on the phone
  until the holder is adopted; unexplained dial_after_terminal / max_attempts_exceeded
  force the lead final (provider is the authority on "never again"); the correction
  applied is in the ERROR log line, not the `rejection` journal row. DND fan-out now
  also runs when a row on a DND phone is freed as `not_placed` (else the run can't exit).
  No final resolve pass at exit: is_done already implies nothing is left to resolve.
  Observation for step 7: seed 42 callback lateness max 888.8 sim min (p90 8.3) — likely
  a callback_at inside the last 60 s of a window (our start cutoff) that the mock counts
  as due then; not a violation.
