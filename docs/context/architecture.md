# Architecture Context

> Role: *how* the system is shaped and why that shape survives failure. The diagrams
> here are written to be reused verbatim in `SUBMISSION.md`.

## Stack

| Layer | Technology | Role |
|---|---|---|
| Language / runtime | Python 3.11+, asyncio | One process, one event loop |
| Framework | FastAPI + uvicorn | Webhook route `POST /webhooks/telephony`, `GET /status` |
| HTTP client | httpx (async) | Provider calls: clock, place call, lookup |
| Data / storage | SQLite (stdlib `sqlite3`), `journal_mode=WAL`, `synchronous=FULL` | The only source of truth |
| External service | Mock telephony provider (`assignment-b-workflow/mock_telephony`) | Places calls, sim clock, webhooks, grading |
| Process guard | `fcntl.flock` on a lock file | Exactly one dispatcher per DB |
| Tests | pytest (+ fake provider, fake clock) | Offline, no network |

## Component Diagram

```
                    ┌───────────────────────── solution (one Python process) ─────────────────────────┐
                    │                                                                                  │
 ┌──────────────┐   │  ┌──────────────┐  sim_now()  ┌──────────────────── control loop (0.1 s) ───────┐ │
 │   PROVIDER   │◄──┼──┤  Clock       │◄────────────┤ resolve_and_sweep() every 0.5 s                  │ │
 │ mock_tele-   │ GET /v1/clock (startup + every 10 s: run-id check)                                 │ │
 │ phony :8099  │   │  └──────────────┘             │ claim_and_dial()   (serial claim)                │ │
 │              │◄──┼── POST /v1/calls {request_id} ┤   └─ create_task(post)  (concurrent dial)        │ │
 │              │◄──┼── GET /v1/calls?request_id=   ┤ resolver: dialing / unknown                      │ │
 │              │◄──┼── GET /v1/calls/{call_sid}    ┤ sweeper:  active > 8 sim min (lost webhook)      │ │
 │              │   │                               └───────────────┬──────────────────────────────────┘ │
 │              │   │                                               │ asyncio.Lock (all writes)          │
 │              │   │  ┌────────────────────────┐                   ▼                                    │
 │              ├───┼─►│ POST /webhooks/        │──────────► ┌──────────────┐                            │
 │              │ call.completed + X-AU-Signature (HMAC)      │   SQLite     │  leads, attempts,          │
 │              │   │  │ telephony  (FastAPI)   │            │   WAL, FULL  │  journal, meta, dnd       │
 └──────┬───────┘   │  └────────────────────────┘            └──────┬───────┘                            │
        │           │  ┌────────────────────────┐                   │                                    │
        │           │  │ GET /status            │◄──── same payload as progress log line                 │
        │           │  └────────────────────────┘                   │ exit: atomic write                 │
        │           └───────────────────────────────────────────────┼────────────────────────────────────┘
        │ GET /admin/leads, /admin/report                           ▼
        └──────────────────────────────────────────► solution.tools.compare ◄── final_state.csv
```

## System Boundaries

- `solution/domain/` — pure business rules: sim clock arithmetic, window maths,
  next-eligible time, priority ordering, gate predicate, result → lead transition,
  final-state precedence. **No I/O**: no sqlite, httpx, asyncio, `time`, logging or files.
  Takes values, returns values. Every rule reads its parameters from the config object.
- `solution/config.py` — loads `campaigns.json` + lead CSVs into frozen dataclasses;
  operational tunables (tick, cutoffs, thresholds) in one `Settings` dataclass.
- `solution/store/` — SQLite schema, connection pragmas, fixture loader, and every
  query. The only module that writes SQL.
- `solution/provider/` — httpx client (clock, place, lookup) returning typed outcomes;
  webhook signature verification.
- `solution/runtime/` — the control loop (`claim_and_dial`, `resolve_and_sweep`), webhook
  route, `/status`, process lock, JSON logger, CSV writer, watchdog.
- `solution/main.py` — CLI entry: `python -m solution.main [--reset] [--strict] [--out]`.
- `solution/tools/compare.py` — diffs `final_state.csv` against `/admin/leads`, prints
  `/admin/report` summary.
- `solution/tests/` — offline tests with a fake clock and a fake provider.

## Storage Model

- **SQLite** at `data/dispatcher.sqlite` (`--db` overrides); process lock at
  `data/dispatcher.sqlite.lock`. Chosen so that the DB, its `-wal`/`-shm` sidecars and
  the lock are all gitignored twice over (`data/` and `*.sqlite*`). A `*.db` name would
  leave `x.db-wal`, `x.db-shm` and the lock **un**ignored, and `.gitignore` is a
  provided file we may not edit.
- Opened with `journal_mode=WAL`, `synchronous=FULL`, `foreign_keys=ON`, and
  `isolation_level=None`: Python's implicit transactions are off, and every write goes
  through one `transaction()` helper that issues `BEGIN IMMEDIATE … COMMIT`, so the
  fence is a visible `COMMIT`. Schema version in `PRAGMA user_version`; a mismatch
  refuses to start (no migrations; `--reset`).
- **Times** are simulated instants stored as fixed-format text: IST,
  `isoformat(timespec="microseconds")`, e.g. `2026-11-12T17:30:00.000000+05:30`,
  written by one helper (`store.times.to_db`). The helper formats **query parameters as
  well as stored values**: a bare `isoformat()` drops zero microseconds, so a
  zero-microsecond instant would have two spellings and `WHERE ready_at <= :now` would
  skip a lead whose `ready_at` is exactly `now` (`padded <= short` is False). Ordering
  is not the issue (text order matches time order); equality is.
- **Rules are never stored.** `campaigns.json` is re-read on every start; only lead
  data is loaded into the DB.
- Nothing derivable is stored: no counters, no tenant on leads, no final-state copies.

```
meta       (key TEXT PRIMARY KEY, value TEXT)
           -- provider_run_id: provider's real_epoch, an *identifier* only; never used in
           --   time arithmetic (clock params are fetched fresh, never persisted)
           -- fixtures_hash: hash of the lead data (campaign → leads file + CSV contents);
           --   mismatch on start ⇒ refuse with a `--reset` hint

leads      (campaign_id TEXT, lead_id TEXT,
            phone TEXT,                      -- exactly as in the CSV: the provider matches
                                             --   the string; normalising could only break it
            state TEXT CHECK(state IN ('pending','retry_wait','callback_wait',
                                       'completed','exhausted','dnd_blocked')),
            ready_at_sim TEXT NULL,
            PRIMARY KEY (campaign_id, lead_id))
           -- no tenant_id (derived from current config), no customer_name (unused PII)

attempts   (request_id TEXT PRIMARY KEY,
            campaign_id TEXT, lead_id TEXT, attempt_no INTEGER CHECK(attempt_no >= 1),
            tenant_id TEXT,                  -- historical fact at dial time; R2 groups by it
            phone TEXT,
            status TEXT CHECK(status IN ('dialing','unknown','active','ended','not_placed')),
            http_status INTEGER NULL,        -- non-null ⇒ provider handler returned
            call_sid TEXT NULL,
            dialed_at_sim TEXT, ended_at_sim TEXT NULL,
            result_status TEXT NULL,
            disposition TEXT NULL,           -- exactly as received, even if unrecognised
            callback_at_sim TEXT NULL,
            CHECK (request_id = campaign_id || ':' || lead_id || ':' || attempt_no),
            UNIQUE (campaign_id, lead_id, attempt_no),
            FOREIGN KEY (campaign_id, lead_id) REFERENCES leads)
           -- the CHECK makes "never add a try counter to request_id" a DB error: it
           --   rejects ':retry2', a zero-padded attempt_no, and a random uuid

dnd_phones (phone TEXT PRIMARY KEY, dnd_at_sim TEXT, source TEXT)
           -- a fact, not a counter. Written in the same txn as a `dnd` result
           --   (source = request_id) and by the `dnd_violation` correction
           --   (source = 'provider_rejection'). The single answer to "is this phone DND?"

journal    (id INTEGER PRIMARY KEY, at_sim TEXT, kind TEXT,
            request_id TEXT NULL, campaign_id TEXT NULL, lead_id TEXT NULL,
            detail TEXT NULL)                -- JSON
           -- append-only; never updated or deleted (step 3: enforced by triggers)
```

**The journal is the only source of every count we report.** Each row is written **in
the same transaction as the state change it describes**, so it can never disagree with
the state and it survives `kill -9` (an in-memory counter would reset to 0 and the exit
summary would report `provider_violations: 0` after a run that had one; re-arming a
rejected row clears `http_status`, so the row itself cannot remember the rejection).
Progress line and exit summary counts are `SELECT kind, COUNT(*) FROM journal GROUP BY kind`.

| `kind` | Written when | `detail` |
|---|---|---|
| `webhook_applied` | a webhook ended an attempt | status, disposition |
| `webhook_duplicate` | a webhook for an already-`ended` attempt | — |
| `webhook_bad_signature` | HMAC mismatch (no state change; own txn) | — |
| `webhook_unknown_request` | `request_id` not in `attempts` (own txn) | — |
| `rejection` | provider returned a violation-class `error` | `error`, `detail`, correction applied |
| `unrecognised_result` | `on_result` returned an anomaly | raw status / disposition |
| `ambiguous_resolved` | a `dialing`/`unknown` row was resolved | outcome: `adopted_active` / `adopted_ended` / `not_placed` / `reposted` / `still_unknown`, and why |
| `lost_webhook_recovered` | the sweeper applied a result no webhook delivered | call age in sim minutes |
| `recovery_pass` | the startup recovery pass ran | rows found per status, outcomes |

The last three are what prove the durability machinery actually ran.

Structural guards (the DB refuses a broken state even if a gate has a bug):

- `CREATE UNIQUE INDEX one_live_call_per_phone ON attempts(phone) WHERE status IN ('dialing','unknown','active')` — **R3**.
- `CREATE UNIQUE INDEX one_live_call_per_lead ON attempts(campaign_id, lead_id) WHERE status IN ('dialing','unknown','active')`.
- `CREATE UNIQUE INDEX one_not_placed_per_lead ON attempts(campaign_id, lead_id) WHERE status = 'not_placed'` —
  attempt numbering (step 3): a lead has at most one `not_placed` row, always its highest
  `attempt_no`, which is re-armed rather than followed by a new number. The numbering
  function cannot drift from its own invariant.
- `CREATE INDEX attempts_by_tenant_status ON attempts(tenant_id, status)` — R2 count.
- `CREATE INDEX leads_claimable ON leads(state, ready_at_sim)` — candidate pre-filter (step 3).
- `journal` triggers `BEFORE UPDATE` / `BEFORE DELETE` → `RAISE(ABORT)`: append-only is
  enforced by the database, not by comment (step 3). `--reset` deletes the file, so the
  triggers never obstruct it.
- Schema version 2 from step 3 (v1 = step 2).
- `dnd_phones` primary key — R8 lookup.

Derived on every tick, never stored: `tenant_inflight`, `phone_inflight`,
"lead has live call", priority (from `state`), and the two attempt counts — which are
**different functions with different meanings**:

| Function | Query | Used for |
|---|---|---|
| `attempts_used(lead)` | `COUNT(*) WHERE status IN ('dialing','unknown','active','ended')` | R4 gate and `exhausted` decision — pessimistic |
| `accepted_attempts(lead)` | `COUNT(*) WHERE status = 'ended'` | `final_state.csv` `attempts` column — calls the provider accepted and finished |

They coincide at exit only because exit requires zero live rows; never substitute one
for the other.

**Candidate selection is a pre-filter, not the authority.** `claimable_leads` narrows in
SQL — state not final, `ready_at_sim IS NULL OR ready_at_sim <= to_db(now)`, campaign in
the currently open set, tenant in the set with free slots — ordered by the priority key
(the `CASE` is generated from `domain.scheduling.PRIORITY`), with **no LIMIT** so a full
tenant or a closed window can never starve the other tenant. `first_blocking_gate` still
runs on every candidate, and `build_lead_view` is re-derived after every claim, because a
tenant can fill up mid-pass. Dropping the gate call because "SQL already filtered" breaks
R2 silently.

**Attempt numbering:** if the lead has a `not_placed` row, re-arm it (same `request_id`,
reset `dialed_at_sim`, clear `http_status`); otherwise `max(attempt_no) + 1` (1 if none).

**In-memory counters — the rule:** a counter may live in memory only if it is never
reported as a run total. Anything that appears in the exit summary is derived from the
journal. (`blocked_by`, reset each progress line, and the watchdog's last-progress
timestamp pass; a watchdog timer restarting after a crash is correct — the restart itself
is progress.)

## Security and Data Handling

- Webhook authenticity: `X-AU-Signature` = hex HMAC-SHA256 of the **raw** body keyed
  with `webhook_secret` from `campaigns.json`; verified with `hmac.compare_digest`
  before JSON parsing. The secret is a local fixture value, not a real credential.
- Data is synthetic (names, phones). Phones and names are not logged beyond
  `campaign_id`/`lead_id`/`request_id`; the DB is local and gitignored.
- Retention: `--reset` wipes the DB and `final_state.csv`. No log file is created;
  stdout only.

## Invariants

1. **No call is ever placed without a committed DB row naming its `request_id`.**
2. `request_id` is derived from `(campaign_id, lead_id, attempt_no)`; never random.
3. All persisted and compared times are simulated time; the wall clock is used only to
   compute `sim_now` from fresh clock params and to measure real-time quiet periods.
4. No counter is stored or cached in memory; every gate re-derives from `attempts`.
5. The provider never enforces a rule for us: every violation-class rejection is our
   bug. Rejections are classified by the body's `error` field, never by HTTP status.
6. Claim serially (one loop, one lock), dial concurrently (`create_task`); never `await`
   the network while holding the DB lock.
7. Attempt status only moves forward along the state machine below; `ended` is absorbing.
   `not_placed` is the one non-forward status: it is re-armed to `dialing` with the
   **same** `request_id`, resetting `dialed_at_sim` and clearing `http_status`.
8. **Never add a try counter to `request_id`.** A second insert for the same
   `(campaign_id, lead_id, attempt_no)` is correctly blocked by the primary key and the
   unique constraint; the fix is to re-arm the existing row, not to mint a new key. A
   different key for the same logical attempt means that if the earlier try *was* in
   fact placed, the provider creates a second call — a real `409`/`429` violation. One
   logical attempt has exactly one `request_id` for the life of the run. A new row
   exists only for a genuinely new `attempt_no`, after the previous attempt reached `ended`.
   Enforced by a CHECK constraint on `attempts`.
9. Every reported count is derived from `journal`, and every journal row is written in
   the same transaction as the state change it describes.
10. `domain/` has no I/O.

## Dial Path — and what happens if we die on each line

```
  sim_now = clock.now()                                  ✗ die: nothing happened. Restart re-fetches clock.
  async with db_lock:
    BEGIN IMMEDIATE
    candidates = eligible leads ORDER BY priority,       ✗ die: txn rolls back. Nothing happened.
                 ready_at, campaign_id, lead_id
    for lead in candidates: gates(lead, sim_now)?        ✗ die: same.
      (window, ready_at, attempts<max, not DND,
       phone not live, lead not live, tenant<max)
    INSERT attempt (or re-arm not_placed row)
      status='dialing', http_status=NULL,
      dialed_at_sim=sim_now                              ✗ die: rolled back. Nothing happened.
    COMMIT
 ═══════════════════════════ THE FENCE ═══════════════════════════════════════════════════════════
    From here every ambiguity is answerable by GET /v1/calls?request_id=<rid>.
  create_task(post(rid))                                 ✗ die before send: row 'dialing', NULL status.
                                                           Restart → lookup 404 → gates pass → re-POST
                                                           same rid (201) | gates fail → quiet period → not_placed.
    send POST /v1/calls {request_id: rid}                ✗ die after send: lookup 200 → adopt.
                                                           lookup 404 (still unparsed) → re-POST same rid
                                                           → 200 replay or 201. Never a second call.
    response:
      201/200 → UPDATE status='active', call_sid,        ✗ die before UPDATE: row 'dialing' → lookup 200 → adopt.
                http_status   (WHERE status='dialing')     (if webhook already ended it, no regression)
      503     → UPDATE status='not_placed', http_status  ✗ die before UPDATE: lookup 404, NULL → re-POST same rid.
      504     → UPDATE status='unknown', http_status=504 ✗ die before UPDATE: lookup resolves either branch.
      timeout / reset → status='unknown', http_status NULL
      rejection → classify by body `error`:
        violation-class → 'not_placed', http_status set, ERROR (error+detail verbatim),
                          `rejection` journal row; --strict aborts (step 3);
                          apply per-kind correction from `detail` (step 4). No re-send.
        unknown_lead    → abort non-zero naming the lead (fixtures bug)
  … call runs at provider …                              ✗ die: provider's webhook retries (0/1/2/4 real s)
                                                           fail → lost. Restart sweeper: GET /v1/calls/{sid}
                                                           or ?request_id= → result → apply.
  webhook arrives: verify HMAC on raw body
    async with db_lock: BEGIN
      UPDATE attempt SET status='ended', result…
        WHERE request_id=rid AND status<>'ended'         ✗ die before COMMIT: no 2xx sent → provider
      if updated: apply lead transition (+ DND fan-out)     redelivers, or sweeper finds it.
    + journal row; COMMIT; reply 200                    ✗ die after COMMIT, before 200: redelivery is a
                                                           duplicate → 0 rows updated → no-op 200.
```

## Attempt Status State Machine

```mermaid
stateDiagram-v2
    [*] --> dialing : claim + COMMIT (the fence)
    not_placed --> dialing : re-armed, SAME request_id
    dialing --> active : 201 / 200
    dialing --> not_placed : 503 / provider rejection (http_status set)
    dialing --> unknown : 504, timeout, reset
    dialing --> ended : webhook before 201
    unknown --> active : resolve: lookup 200 (state active) / re-POST 201|200
    unknown --> ended : resolve: lookup 200 with result
    dialing --> active : resolve (after crash): lookup 200
    unknown --> not_placed : resolve: 404 & http_status set\nor 404 & NULL & gates fail & quiet > 3 real s\nor re-POST 503
    dialing --> not_placed : resolve (after crash): same rule as unknown
    active --> ended : webhook / sweep (> 8 sim min) lookup
    ended --> [*]
```

On startup `dialing` and `unknown` are handled identically: both ask "was this call
placed?" and get the answer from the same lookup.

## Resolving an Ambiguous Attempt (`dialing` or `unknown`)

1. `GET /v1/calls?request_id=rid`. **`200`** → adopt: `active`, or `ended` + apply result.
2. **`404`** and `http_status` **non-null** → the provider's handler returned, so the
   `404` is final → `not_placed`; attempt and slot freed.
3. **`404`**, `http_status` **NULL**, and **all gates pass now** → re-POST the **same**
   `rid` (idempotent): `201`/`200` → `active`; `503` → `not_placed`; `504` → stay
   `unknown`, retry next pass.
4. **`404`**, `http_status` **NULL**, gates **fail** (window closed, phone DND, lead
   terminal) → re-POSTing would itself be a violation, so wait: `not_placed` only once
   `(sim_now − dialed_at_sim) / speed > 3` real s. Until then keep the row `unknown`,
   keep its slot, look up again next pass.

The quiet period is measured from `dialed_at_sim`, not from recovery start: a restart
already spends more than a second, so most rows qualify immediately. The genuine
ambiguity is "sent but not yet parsed" — milliseconds — because the provider registers
a call with no `await` between its replay check and registration, and the pre-create
504 path never registers. A slot and an attempt stay held until `ended` or `not_placed`.

## Handling Provider Rejections

By the time a violation-class rejection arrives the violation is already recorded and
permanent, so this is **diagnosis and damage limitation**, not recovery. Each
`reject()` `detail` carries the provider's ground truth about the state we got wrong.
Always: log `error` and `detail` verbatim at ERROR; mark the row `not_placed` with
`http_status` set (no attempt consumed; the `request_id` stays reusable because
rejected requests are not stored); apply the correction; increment
`provider_violations`. The correction makes our own gate block for the right reason,
so **no second request goes out**: one gate bug costs one violation.

| `error` | `detail` gives | Local correction |
|---|---|---|
| `retry_too_early` | `earliest=<iso>` | `ready_at_sim = earliest`. Our retry maths was early. |
| `callback_too_early` | `callback_at=<iso>` | `ready_at_sim = effective_open(callback_at)`. |
| `outside_calling_window` | `sim_now=<iso>` | `ready_at_sim = effective_open(their sim_now)`; log the gap between their `sim_now` and ours (non-trivial gap ⇒ clock bug). |
| `tenant_concurrency_exceeded` | `active=N max=M` | Log N vs our derived count; re-derive next tick. No state change. |
| `concurrent_dial_same_phone` | holding `call_sid` | `GET /v1/calls/{sid}` → which lead holds the phone ⇒ the row we fail to account for; resolve it. |
| `dnd_violation` | — | Insert phone into `dnd_phones` (source `provider_rejection`); re-evaluate every lead on the phone. |
| `dial_after_terminal` | `lead already <disp>` | Resolve **every** non-`ended` attempt of this lead by lookup; the real result sets `completed` and `last_disposition`. The detail's disposition is a cross-check only. |
| `max_attempts_exceeded` | `attempts=N` | Provider counted more than us ⇒ signature of a **wrongly trusted 404**. Re-look-up this lead's `not_placed` rows by `request_id`; adopt any that exist. Then `exhausted` unless a recovered result makes it `completed`. |

- `unknown_lead`, `invalid_json`, `missing_field` (no violation; body shape
  `{"detail": {"error": …}}`) → abort non-zero naming the lead: a fixtures or client bug
  no retry can fix.
- **Final state**: transient kinds change nothing; `dnd_violation` → `dnd_blocked`
  unless already final (precedence governs); the two lookup kinds end in whatever the
  recovered results say. A lead still unresolvable at exit gets its best value by
  precedence, an ERROR line, and a slot in the exit summary — never a fourth value,
  never a missing row.
- **Modes**: `--strict` (from step 3 on) aborts non-zero on the first violation-class
  rejection, dumping the request, response body, our derived counts and the lead's row.
  Normal (submission default) corrects, continues, and reports the total at exit.
- **Not the watchdog's job**: the watchdog detects "nothing happening when something
  should"; rejections are "something happened that shouldn't". They surface via ERROR
  logs, the progress-line counter, the exit summary and `--strict`.

## Lead Lifecycle State Machine

```mermaid
stateDiagram-v2
    [*] --> pending : fixture load
    pending --> pending : attempt live (derived, not a state)
    pending --> Applying : attempt ended
    retry_wait --> Applying : attempt ended
    callback_wait --> Applying : attempt ended

    state Applying <<choice>>
    Applying --> completed : disposition terminal\n(interested, not_interested,\nwrong_number, dnd)
    Applying --> exhausted : attempts_used ≥ max_attempts
    Applying --> dnd_blocked : phone is DND (another lead)
    Applying --> callback_wait : callback_requested\nready_at = callback_at
    Applying --> retry_wait : no_answer/busy → +60 min\nfailed → +15 min

    pending --> dnd_blocked : phone DND elsewhere, no live call
    retry_wait --> dnd_blocked : phone DND elsewhere, no live call
    callback_wait --> dnd_blocked : phone DND elsewhere, no live call

    completed --> [*]
    exhausted --> [*]
    dnd_blocked --> [*]
```

The `Applying` checks run **top to bottom**, which *is* the precedence
`completed` > `exhausted` > `dnd_blocked`. A `dnd` result on lead A makes A `completed`
and fans out to every other non-final lead on A's phone with no live attempt; a lead with
a live attempt is caught by `Applying` when its call ends. `callback_requested` on the
final allowed attempt lands on `exhausted` (row 2 before row 4).

## Rule → Enforcement Map

| Rule | Enforced where | Backstop |
|---|---|---|
| R1 window | `domain.windows.can_start(t, campaign, regulatory, cutoff)` inside `domain.gates`; claim time = `sim_now` | resolver step 4 re-checks before any re-POST |
| R2 tenant concurrency | `store` query: live attempts by `tenant_id` (index `attempts_by_tenant_status`), compared in `domain.gates`; claim is serial under `db_lock` | pessimistic `dialing`/`unknown` hold slots |
| R3 one call per phone | `domain.gates` "phone not live" | **partial unique index `one_live_call_per_phone`** |
| R4 max attempts | `domain.gates` `attempts_used < max_attempts`; `not_placed` excluded | `UNIQUE(campaign_id, lead_id, attempt_no)`; derived `request_id` ⇒ replay not new call |
| R5 retry wait | `domain.transitions.on_result` sets `ready_at` from provider `ended_at` | gate `ready_at ≤ sim_now` |
| R6 callbacks + priority | `on_result` sets `ready_at = callback_at`; `domain.priority` sort key `(priority, ready_at, campaign_id, lead_id)` | — |
| R7 terminal | `on_result` → `completed`; candidate query excludes final states | gate checks lead state |
| R8 global DND | `on_result` writes `dnd_phones` + fan-out in same txn; gate "phone not in `dnd_phones`" | resolver step 4; `dnd_violation` correction |
| R9 no lost leads | `domain.final_state` precedence; exit only if all final **and** no live attempts; stall watchdog | compare script |
| At-most-once | the fence + derived `request_id` + resolver | `one_live_call_per_lead` index |
| Unrecognised result (dead code) | `domain.transitions.on_result` guard → `completed` + `anomaly`; webhook/sweeper reply 2xx, store disposition raw, ERROR + `unrecognised_results` counter | `--strict` aborts |
| Any gate bug | — | rejection correction table above: one violation, no cascade |
| Webhook idempotency | `UPDATE … WHERE status<>'ended'`, apply only if a row changed | `journal` (`webhook_duplicate`) |

## Control Loop and Cadence

At 600× a whole call is sub-second in real time (`failed` 5–17 ms, `no_answer` 50–75 ms,
`completed` 125–650 ms; zen's Thu window is 3 real s). Thresholds are in sim time;
sleeps are real time = sim / speed.

- **One loop**: `resolve_and_sweep()` (throttled to 0.5 real s) then `claim_and_dial()`,
  sleep 0.1 real s. One loop means freeing a slot can never interleave with claiming one.
- Provider POSTs fire with `create_task`; only the claim is serial.
- The webhook handler is the third writer. All DB writes go through one `asyncio.Lock`
  (hold time ≈ 50–100 µs); never `await` network while holding it.
- Sweep: `active` rows older than 8 sim min are looked up (longest call is 390 sim s).
  Early polling is harmless.
- Every ~10 real s the sweeper re-fetches `/v1/clock`; a changed `real_epoch` aborts
  the run loudly (provider restarted; our state no longer matches it).
- Throughput is bound by retry/callback waits, not slots (~1025 sim min of calls over
  ~22 sim h across 7 slots); tick rate only affects callback lateness.
- Stretch (step 7 only): event-driven wake — sleep `clamp(next_interesting/speed, 0.01, 0.5)`,
  webhook sets an `asyncio.Event`.

## Startup, Exit and Watchdog

- **Startup**: `flock` (fd held in a module-level variable for the process lifetime; on
  failure print the holder PID if known, exit non-zero) → open DB → `GET /v1/clock` →
  compare `meta.provider_run_id` (mismatch ⇒ refuse; `--reset` wipes DB + CSV and
  reloads) → load fixtures idempotently → start uvicorn → loop. Recovery is the first
  resolver pass.
- **Exit**: all leads final **and** zero `dialing`/`unknown`/`active` → final
  `resolve_and_sweep()` → atomic CSV write → summary line → exit 0.
- **Stall watchdog**: if > 5 real s pass with no attempt created and no lead state
  change, no live attempts, and some non-final lead has
  `effective_open(max(ready_at, sim_now)) ≤ sim_now`, log ERROR with that lead and its
  `blocked_by` gate. Overnight (~13 sim h, ~78 real s, every window shut) the earliest
  dialable instant is in the future, so it stays quiet.

## Why This Survives `kill -9`

Everything the dispatcher knows lives in SQLite, committed in WAL mode, so a `kill -9`
loses only what was never committed — and nothing uncommitted has touched the outside
world, because of the invariant: no call is placed without a committed row naming its
`request_id`. After the commit, every possible crash leaves a row in `dialing`,
`unknown` or `active`. Each of those holds its tenant slot, its phone and its attempt
number, so a restarted process cannot double-book them. The restarted process derives
all counters from the table again, and its first resolver pass asks the provider
about every such row, by a key both sides know. The provider answers definitively
(`200`), or the row is re-sent with the same key, which can only ever create one call,
or it waits out a quiet period. Webhooks lost while we were dead are recovered by the
sweeper. Duplicates are no-ops because results are applied with a conditional update.
Recovery is not a special mode; it is the same resolver that handles a 504.

## Considered and Rejected

- **Temporal**: durable timers and control flow, but activities are at-least-once, so
  the `request_id` + lookup logic is still required; and the constraints (tenant
  concurrency, phone exclusivity, global DND, global priority) are cross-entity, which
  fits one table better than one workflow per lead. Attractive at 1M leads/day, but a
  central concurrency broker is still needed.
- **Multiple processes / horizontal scale**: needs Postgres + `SELECT … FOR UPDATE SKIP
  LOCKED` and a dispatcher lease. The `flock` here only guards against the run command
  being wrapped in a backgrounding shell script (so `kill -9` misses the real process)
  and against starting it twice; a single process has no children to orphan.
- **Heartbeat lease table**: looks fresh right after `kill -9`, so a quick restart would
  have to wait; `flock` is released by the kernel instantly.
