# Durable Campaign Dispatcher (Agentic Universe take-home, Assignment B)

> Role: this file is the **spec** — *what* the system must do. It is frozen once
> approved; changes go through `progress-tracker.md` → Architecture Decisions first.
> The assignment README (`assignment-b-workflow/README.md`) is the spec of record;
> where it and the provider source (`mock_telephony/server.py`) differ, the provider
> source wins, because it is the grader.

## Overview

A single-process Python service that dials 200 leads across 3 campaigns through a
mock telephony provider, obeying calling windows, per-tenant concurrency, per-phone
exclusivity, retry and callback timing, and global DND — and that keeps every one of
those guarantees when the provider returns 503s and ambiguous 504s, drops or
duplicates webhooks, and when the service itself is `kill -9`'d at arbitrary points.
It is for the Agentic Universe graders, who run it against an unseen provider seed,
kill it a few times, and diff its `final_state.csv` against the provider's
`/admin/leads`. The problem it solves: deciding who to call and when, placing each
call **at most once**, and never losing a lead.

## Goals

1. `violation_count: 0` in `/admin/report` on an unseen seed, with chaos on
   (`--failure-scale 1`) and with 3× `kill -9` + restart mid-run.
2. `final_state.csv` matches `/admin/leads` exactly for all 200 leads
   (`final_state`, `attempts`, `last_status`, `last_disposition`).
3. Runs from a clean clone with one documented command; `pytest` passes with no
   network and no mock server.
4. Every business rule is driven by `campaigns.json`, so a requirement changed live in
   the interview is a config edit plus at most one function.

## Core Flow

1. **Start:** take the process lock; open SQLite; fetch `GET /v1/clock`; check the
   provider-run identifier against the DB (refuse on mismatch unless `--reset`);
   load fixtures idempotently; start the webhook route.
2. **Recover:** the resolver runs over every `dialing` / `unknown` / stale `active`
   attempt. There is no separate recovery code path — restart recovery *is* the resolver.
3. **Loop (every 0.1 real s):** `resolve_and_sweep()` (throttled to 0.5 real s), then
   `claim_and_dial()`: pick the best eligible lead, check every gate against the DB,
   commit an attempt row (**the fence**), then fire `POST /v1/calls` as a task.
4. **Results:** the webhook route (or the sweeper, for lost webhooks) marks the attempt
   `ended` and moves the lead to `completed` / `callback_wait` / `retry_wait` /
   `exhausted` / `dnd_blocked`, propagating DND to other leads on the same phone.
5. **Finish:** when every lead is final **and** no attempt is `dialing`/`unknown`/`active`,
   run one last `resolve_and_sweep()`, write `final_state.csv` atomically, print the
   summary line, exit 0.

## Features

### Dispatching (R1–R7)

- Calling window = campaign window ∩ regulatory window, in IST, on the listed days;
  no call started in the last 60 simulated seconds before close.
- Tenant concurrency shared across that tenant's campaigns; one live call per phone
  across all campaigns.
- At most `max_attempts` accepted calls per lead per campaign.
- Retry waits and callback times measured from the provider's `ended_at` / `callback_at`.
- Priority: due callbacks (0) > due retries (1) > fresh leads (2).

### Durability

- At-most-once dialling via a committed `request_id` before every POST.
- 503 → not placed; 504 / timeout / crash → resolved with `GET /v1/calls?request_id=`.
- Webhooks: HMAC-verified, idempotent, may arrive before the 201.
- Lost webhooks recovered by sweeping `active` rows older than 8 simulated minutes.
- Survives `kill -9` at any line; provider restarts detected at startup and mid-run.

### Compliance (R7–R9)

- Terminal dispositions end the lead; DND blocks the phone globally.
- Every lead ends in exactly one of `completed` / `exhausted` / `dnd_blocked` by precedence.

### Operability

- Structured JSON log lines on stdout; progress line every 30 sim minutes, identical
  in shape to `GET /status`.
- Stall watchdog (stalls only — never rejections); violation-class rejections are
  corrected from the provider's `detail` and counted; `--strict` aborts on the first;
  compare script that diffs our CSV against `/admin/leads`.

## Business Rules — as this system enforces them

All times are **simulated** time from the provider clock, compared in IST. Every
parameter comes from `campaigns.json` unless stated.

| # | Rule as enforced |
|---|---|
| R1 | A call may be **started** only at sim instant `t` where `t` is inside the campaign `window` on an allowed `days` entry **and** inside `regulatory_window`, using `[open, close − start_cutoff)` with `start_cutoff = 60` sim s (config). We do **not** use the provider's 120 s grace on either side; it is slack for clock skew, not budget. A call in progress at close may finish. |
| R2 | Count of a tenant's attempts in `dialing`/`unknown`/`active` must be `< max_concurrent_calls` before claiming. Shared across all the tenant's campaigns. |
| R3 | No new attempt for a phone that has any attempt in `dialing`/`unknown`/`active` in **any** campaign. Backed by a partial unique index (see `architecture.md`). |
| R4 | `attempts_used(lead)` = count of rows in `dialing`/`unknown`/`active`/`ended` for the lead; must be `< max_attempts`. (Distinct from `accepted_attempts`, used by the CSV.) `not_placed` rows do not count. Pessimistic: an ambiguous row counts until proven not placed. |
| R5 | After result `no_answer`/`busy`/`failed`, `ready_at = ended_at + retry_policy[<status>_minutes]`. `ended_at` is the provider's value from the result, never our receipt time. |
| R6 | After `callback_requested`, `ready_at = callback_at`. Eligible at `effective_open(max(ready_at, now))`. Ordering: callbacks (0) before retries (1) before fresh (2). |
| R7 | `interested`, `not_interested`, `wrong_number`, `dnd` → lead `completed`; never dialled again. (The set lives in one config constant: `campaigns.json` has no disposition catalogue.) |
| R8 | Once any result carries `dnd` for a phone (or the provider tells us via a `dnd_violation` rejection), no attempt for that phone is ever claimed again in any campaign. Every other non-final lead on that phone with no live attempt becomes `dnd_blocked`; one with a live attempt is re-evaluated when that call ends. |
| R9 | Final state by precedence **`completed` > `exhausted` > `dnd_blocked`**. Run is done only when every lead is final and no attempt is live. |

## Output Contract

`final_state.csv`, written to the repo root by default (`--out` overrides), sorted by
`campaign_id, lead_id`, written to a temp file in the same directory then `os.replace()`d:

```
campaign_id,lead_id,final_state,attempts,last_status,last_disposition
c_acme_feedback,fb_0001,completed,2,completed,interested
c_acme_feedback,fb_0002,exhausted,3,no_answer,
```

- `final_state`: `completed` | `exhausted` | `dnd_blocked`
- `attempts`: **`accepted_attempts(lead)`** = count of the lead's attempts with status
  `ended` — calls the provider accepted. This is *not* the R4 gate count,
  `attempts_used(lead)` (pessimistic: `dialing`/`unknown`/`active`/`ended`). The two
  coincide at exit because exit requires zero live rows, but the CSV must never depend on
  that: it always uses `accepted_attempts`.
- `last_status` / `last_disposition`: from the lead's **most recent ended** attempt
  (highest `attempt_no` with status `ended`); empty if none; `last_disposition` empty
  when the provider's disposition is null.

## State Tables

**Attempt status** — this enum *is* the crash-safety mechanism.

| status | meaning | counts as attempt | holds a slot |
|---|---|---|---|
| `dialing` | row committed; POST in flight, or the process died here | yes | yes |
| `unknown` | 504 or network error; may or may not exist | yes | yes |
| `active` | provider confirmed; call running | yes | yes |
| `ended` | result applied | yes | no |
| `not_placed` | confirmed never placed (503, any provider rejection, or a trusted `404` on resolve) | **no** | no |

**Lead state**

| state | final | priority | meaning |
|---|---|---|---|
| `pending` | no | 2 | never dialled |
| `retry_wait` | no | 1 | waiting `ready_at` after no_answer/busy/failed |
| `callback_wait` | no | 0 | waiting `ready_at = callback_at` |
| `completed` | yes | — | a terminal disposition (incl. `dnd` on *this* lead) |
| `exhausted` | yes | — | `max_attempts` used, no terminal disposition |
| `dnd_blocked` | yes | — | phone is DND elsewhere; lead neither completed nor exhausted |

A lead with a live attempt keeps its last non-final state; "is dialling" is derived
from the attempts table, never stored.

## Core Invariant

> **No call is ever placed without a committed database row naming its `request_id`.**

`request_id = "{campaign_id}:{lead_id}:{attempt_no}"` — derived, not random. One logical
attempt can only ever produce one key, so any re-entrant send is a harmless `200`
replay instead of a `409` violation. `attempt_no` advances only when an attempt is
confirmed accepted or is ambiguous; a `not_placed` row is re-armed with the **same**
`request_id`, and if that "not placed" verdict were ever wrong the provider answers
`200` and we adopt the existing call.

## Verified Provider Facts (given; re-checked against `server.py`)

- 200 leads: `c_acme_renewals` 70, `c_acme_feedback` 60, `c_zen_winback` 70.
  Tenants: `acme_insurance` max 4, `zen_retail` max 3, per tenant across campaigns.
- 15 phones appear in both acme campaigns; none cross tenants.
- Clock starts Thu 12 Nov 2026 17:30 IST at 600×. Windows: renewals 10:00–19:00
  Mon–Sat; feedback 11:00–20:30 daily; zen 09:30–18:00 Mon–Fri; regulatory 09:00–21:00.
  All campaign windows sit inside the regulatory window, so the intersection is
  covered by a synthetic test, not by fixtures.
- Expected run: ~410 accepted calls; ends ~Fri 13 Nov mid-afternoon sim (~2.2 real min
  at 600×); ≈140 completed / ≈60 exhausted / 0–1 dnd_blocked. **A green CSV diff barely
  exercises R8; violations do.**
- Same `request_id` replayed → `200`, same call, no violation, no extra attempt.
  New `request_id` while the lead has a live call → `409`, permanent violation.
- A violation is recorded only by `reject()`, for exactly eight `error` kinds:
  `outside_calling_window`, `dnd_violation`, `dial_after_terminal`,
  `max_attempts_exceeded` (422), `concurrent_dial_same_phone` (409),
  `tenant_concurrency_exceeded` (429), `retry_too_early`, `callback_too_early` (422).
  Body shape: `{"error": <kind>, "detail": <string>}`. `unknown_lead` (422),
  `invalid_json` / `missing_field` (400) come from `HTTPException`, record **no**
  violation, and have the shape `{"detail": {"error": <kind>, …}}`. So a 422 alone is
  not bad news — classify by `error`. 503/504 are never violations. Rejected requests
  consume no attempt and are not stored (the `request_id` stays reusable).
- 504 is two-sided: a pre-create branch (nothing registered, 2 s sleep) and a
  post-create branch (call registered and running, 2 s sleep, response lost).
- `GET /v1/calls?request_id=`: `404` never registered, `200` exists, full result once ended.
  The handler has no `await` between the replay check and registration, so registration
  is atomic with respect to the provider's event loop.
- `--failure-scale 0` disables all chaos (503, 504, lost/duplicate webhooks, webhook-
  before-201). A clean run there proves rules only; durability paths are unit-tested
  against a fake provider.
- The lead that receives `dnd` ends `completed`; only *other* not-final leads on that
  phone become `dnd_blocked`. A lead at max attempts with a live call is `incomplete`
  to the provider until the call ends. `callback_requested` on the last allowed attempt
  → `exhausted`; dialling it would be `max_attempts_exceeded`.
- Webhook delivery retries with 0/1/2/4 **real**-second backoff, so a legitimate webhook
  can be up to ~70 sim minutes late; while we are dead, deliveries give up (= lost).
- **The disposition vocabulary is closed.** `plan_outcome` (`server.py:172`) is the only
  place a disposition is chosen; the list at `server.py:186` is literal: `interested`,
  `not_interested`, `callback_requested`, `wrong_number`, `dnd`. `TERMINAL`
  (`server.py:35`) holds four of them, so `callback_requested` is the only non-terminal
  disposition that can arrive. `no_answer`/`busy`/`failed` always carry a null
  disposition (`:178`, `:181`); every `completed` call carries one of the five
  (`:188`). Enumerated across 200 leads × 3 attempts × 6 seeds: no exceptions. The
  unrecognised-result guard is therefore dead code (see Ambiguities).
- Provider measures callback lateness against `next_open(callback_at)` of the
  **campaign** window only.

## Ambiguities — calls taken (feed `SUBMISSION.md`)

| Question | Call | Why |
|---|---|---|
| Use the provider's 120 s window grace? | No; strict open, close − 60 s | Grace is skew tolerance; 200 ms latency = 2 sim min at 600× |
| Order within one priority class | `ready_at` asc, then `campaign_id`, `lead_id` | Deterministic, oldest-due first; minimises callback lateness |
| A blocked head-of-queue lead | Skip it and try the next candidate (no head-of-line blocking) | A saturated tenant must not starve the other tenant |
| When a `404` means "not placed" | Rule in `architecture.md` → Resolving an Ambiguous Attempt | Being wrong costs a permanent violation; being slow costs latency |
| Callback outside the window | Dial at the next opening of campaign ∩ regulatory | R6 text; equals the provider's measure for these fixtures |
| DND arrives while another lead on that phone has a live call | Let it finish; apply precedence when it ends | Provider treats busy leads as `incomplete`, same outcome |
| Webhook for an unknown `request_id` | Reply 2xx, log ERROR, apply nothing | Not ours (or a provider restart, caught separately); avoid redelivery storms |
| Bad signature | Reply 401, apply nothing, log WARN | Authenticity before parsing |
| Provider rejection | Classify by the body's `error` field, never the HTTP status. Violation-class → row `not_placed`, apply the local correction from the provider's `detail`, no re-send, continue (`--strict` aborts). `unknown_lead` → abort non-zero. No quarantine state. | The violation is already permanent; optimise for diagnosis and damage limitation — one gate bug costs one violation, not a cascade or a hung run |
| Unrecognised result (disposition outside the five, `completed` with null disposition, unknown status, callback without `callback_at`) — cannot occur per verified facts | Reply 2xx; ERROR with raw value + ids; `unrecognised_results` counter in progress line and exit summary; store the disposition exactly as received; lead → `completed`; `--strict` aborts with the body and lead row | Raising would make the webhook non-2xx → retries → sweeper re-raises → lead never final → hung run, no CSV. `completed` cannot cause a violation, always lets the run finish, and is contract-legal; inventing a retry delay would be the real guess |
| A rule changed live in `campaigns.json` | Rules are re-read on every start, never stored. The provider reads `campaigns.json` once at its own start (`server.py:261`), so a change the provider must also enforce needs a provider restart ⇒ new run ⇒ `--reset`. A change on our side alone is safe only if it **narrows** what we do (stricter window, lower limit); **widening** ours without restarting the provider is an immediate violation | Config-driven rules without stale copies; makes the interview change path explicit |
| A lead we genuinely cannot resolve at exit | Best value by precedence, ERROR naming the lead, listed in exit summary | Contract allows only 3 values; a missing row breaks R9 |
| Where terminal dispositions are defined | One config constant | Not in `campaigns.json` |
| Process lock | `fcntl.flock`, POSIX-only, no Windows path | Kernel releases it on `kill -9` |

## Scope

### In Scope

- R1–R9 with 0 violations; idempotent HMAC-verified webhooks; 503 / ambiguous 504;
  lost-webhook recovery; `kill -9` survival; provider-restart detection.
- `final_state.csv` (atomic), compare script, `/status` + progress line, `--strict`, `--reset`.
- Offline tests: window maths, next eligible time, priority, final-state precedence,
  gate predicate, attempt resolution against a fake provider.
- `SUBMISSION.md` with state diagrams; `AI_USAGE.md` from `notes/ai_log.md`.

### Out of Scope

- Temporal (documented as the considered alternative), horizontal scale / Postgres /
  `SKIP LOCKED`, Windows support, a log file by default, modifying any provided file
  (including `.gitignore` and `requirements.txt` beyond adding our dependencies).
- Event-driven wake (callback-lateness stretch) unless step 7 has time.

## Success Criteria

1. `pytest` green offline.
2. `--failure-scale 0`: `violation_count == 0`, CSV matches `/admin/leads`.
3. `--failure-scale 1`: `violation_count == 0`, CSV matches.
4. `--failure-scale 1` with 3× `kill -9` + plain restart: `violation_count == 0`, CSV
   matches, no lead lost.
5. Three different provider seeds: all of the above.
6. Exit summary shows `provider_violations: 0` (violation-class rejections we received).

## Quality and Evaluation

- **Answer key**: the provider's `GET /admin/leads` and `GET /admin/report` for the
  same run; diffed by `python -m solution.tools.compare`.
- **Metrics** (ours derived from the `journal` table, so they survive `kill -9`): `violation_count` (and by type), CSV row mismatches, our observed max
  concurrency per tenant, `callback_lateness_minutes` p50/p90/max, violation-class
  rejections we received, unresolved leads.
- **Targets**: 0 violations, 0 mismatches, 0 rejections, 0 unresolved; callback lateness reported,
  not gated (best effort).
