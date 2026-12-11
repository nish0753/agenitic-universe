# Submission

## Candidate

- **Name:** Nishant Kumar
- **Assignment chosen:** B (Workflow — Durable Campaign Dispatcher)
- **Time spent (honest estimate):** 10 hours

## How to run

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
pytest -q                     # offline: no network, no mock provider needed
```

```bash
# terminal 1
cd assignment-b-workflow && python -m mock_telephony --speed 600 --failure-scale 1 --seed 7

# terminal 2
python -m solution.main --reset     # fresh run
python -m solution.main             # resume after kill -9 (no --reset)
python -m solution.tools.compare    # diff final_state.csv against /admin/leads
```

The run command is the Python process itself, so `kill -9` hits the dispatcher. `--reset`
refuses unless the provider has restarted, because wiping local state while the provider
still remembers every call would make the two disagree silently.

Output `final_state.csv` at the repository root (`--out` overrides); state in
`data/dispatcher.sqlite`; webhook port 8200, with `GET /status` live during the run.

## Design

One Python process: an `asyncio` loop, a FastAPI webhook server, and SQLite in WAL mode
with `synchronous=FULL`. Four layers, split by what each can be tested without —
`domain/` is pure business rules (a test fails if it imports anything beyond
`dataclasses`, `datetime`, `enum` and `typing`), `store/` owns all SQL and every transaction, `provider/` turns HTTP responses
into four typed outcomes, and `runtime/` is the only concurrent layer. `tools/compare.py`
sits outside all four and imports nothing from `solution/`, so it cannot share a bug with
the code it checks. Business time comes from the provider's clock, fetched fresh at every
start and never persisted.

**At-most-once dialling.** The design rests on one rule:

> No call is placed without a committed database row naming its `request_id`.

One `asyncio.Lock` makes claims serial. A claim checks every gate and commits a `dialing`
row in a single transaction; only then is the POST sent, and the lock is never held across
the network. That commit is the fence: before it nothing has happened in the world, and
after it any crash leaves a row whose key the provider also knows, so
`GET /v1/calls?request_id=` answers definitively — `404` means never placed, `200` means
adopt it.

`request_id` is `"{campaign_id}:{lead_id}:{attempt_no}"` — derived, never random and never
a retry counter, so one logical attempt can only ever produce one key and a duplicate
request is a harmless replay. A `CHECK` constraint rejects any other shape.

Three partial unique indexes back up the gates, so a bug of mine fails as an
`IntegrityError` in my process instead of a violation at the provider: one live call per
phone (R3), one live attempt per lead, one `not_placed` row per lead.

### Lead state machine

```mermaid
stateDiagram-v2
    [*] --> pending
    pending --> Applying : call placed and finished
    retry_wait --> Applying
    callback_wait --> Applying

    state Applying <<choice>>
    Applying --> completed : terminal disposition
    Applying --> exhausted : attempts used up
    Applying --> dnd_blocked : phone already DND
    Applying --> callback_wait : callback requested
    Applying --> retry_wait : no_answer/busy +60 min, failed +15 min

    pending --> dnd_blocked : phone went DND via another lead
    retry_wait --> dnd_blocked
    callback_wait --> dnd_blocked
```

`Applying` is not a state: it is `on_result`, and its branches are drawn in the order the
code checks them, which is what enforces the precedence
`completed > exhausted > dnd_blocked`. `dnd_blocked` is reached two ways — a lead whose
own call ends on a phone already marked DND, and the fan-out that settles every other
lead on that phone.

Two consequences worth naming: a lead that itself answered `dnd` is **`completed`**, since
`dnd` is terminal, so only _other_ leads on that phone become `dnd_blocked`; and a
callback requested on the last allowed attempt leaves the lead `exhausted`, because
honouring it would exceed the attempt limit.

### Attempt statuses

`dialing` and `unknown` are deliberately pessimistic: each holds its tenant slot and its
attempt until the provider says otherwise.

| status       | meaning                                   | counts as an attempt | holds a slot |
| ------------ | ----------------------------------------- | -------------------- | ------------ |
| `dialing`    | row committed, POST in flight, or we died | yes                  | yes          |
| `unknown`    | 504, timeout or reset — may not exist     | yes                  | yes          |
| `active`     | provider confirmed                        | yes                  | yes          |
| `ended`      | result applied                            | yes                  | no           |
| `not_placed` | confirmed never placed                    | **no**               | no           |

On restart, `dialing` and `unknown` ask the same question as a 504 does, so crash recovery
is not separate code — it is the same resolver, run once at startup. A `not_placed` row is
re-armed to `dialing` with the **same** `request_id`. Full transition diagram in
`docs/context/architecture.md`.

## Decisions & assumptions

| Decision | Why | Alternative considered |
| --- | --- | --- |
| SQLite in WAL mode, one durable local store | The claim transaction is the fence, so it has to be one explicit, testable commit. Runs from a clean clone. | Temporal with Postgres — its activities are at-least-once, so I would still write the `request_id` lookup myself. |
| One process, `fcntl.flock` lock file | Makes `kill -9` recovery one code path. The kernel releases the lock the instant the process dies. | A heartbeat lease, which still looks fresh right after `kill -9`. |
| Stop dialling 60 simulated seconds before a window closes | At 600× a 200 ms round trip is two simulated minutes, so a call started near the close can land outside it. | The provider's 120-second grace — that is its tolerance for clock skew, not budget for me. |
| Trust a 404 only when an HTTP status was recorded | If I never saw a response the request may still be in flight. Otherwise I re-send the same `request_id`, or wait 3 real seconds from the dial. | Trusting every 404, which can free a slot for a call that was placed. |
| Two different attempt counts | The R4 gate counts `dialing`, `unknown`, `active`, `ended`; the CSV's `attempts` counts only `ended`. | One count for both — it either breaks the limit or under-reports. |
| Stored times are fixed-width IST text with microseconds | A bare `isoformat()` drops zero microseconds, giving one instant two spellings. Ordering survives, equality does not, so `ready_at <= now` would skip a lead due exactly now. | Integer microseconds — sorts fine, unreadable while inspecting the DB. |
| `--reset` refuses unless the provider restarted | Wiping my state while the provider remembers every call makes the two disagree in a way nothing else detects. | Letting it always run and remembering the rule. |
| Every reported total comes from an append-only journal | In-memory counters reset on `kill -9`, so the summary would report zero violations after a run that had one. | Counters in memory, or stored totals updated alongside each change. |

## Failure modes considered

- **`kill -9` at any point.** Nothing is dialled before its row commits, so every crash
  leaves a `dialing`, `unknown` or `active` row. Startup resolves each by `request_id` and
  sweeps stale active calls.
- **Ambiguous 504.** One provider branch fires before the call exists, another after, so
  the status code says nothing. I ask instead of assuming.
- **A webhook that beats the 201.** Every status update is conditional on the row still
  being `dialing`, so a result that already landed is never overwritten.
- **Duplicate and lost webhooks.** Applying a result is idempotent, and a call still
  active after 8 simulated minutes — longer than the longest possible call — is looked up
  directly, which recovers the ones never delivered.
- **A forged webhook.** HMAC-SHA256 verified with `compare_digest` over the raw request
  bytes, before parsing.
- **A rule rejection.** Classified by the `error` in the body, not the HTTP status, since
  `unknown_lead` is also a 422 and is not a violation. The `detail` carries the provider's
  own view, so I correct my state from it rather than re-sending.

**Not handled:** more than one process or host (POSIX `flock`, one SQLite file); schema
migrations (a version change requires `--reset`); the provider losing its state mid-run,
which aborts loudly rather than producing a result I can't trust.

## Testing

- **335 offline tests**, no network and no mock provider. They cover the scheduling rules
  against a fake clock, the schema's constraints, every resolver branch against a fake
  provider I can drive deterministically, and the webhook receiver end to end.
- Live runs on seeds 7, 42 and 11 at `--failure-scale 1`, including one with a `kill -9`
  while calls were in flight — the run below.
- **Not automated:** the `kill -9` drill is manual, and I have not gone beyond the 200
  leads in the fixtures.

## Results

```json
{
  "sim_now": "2026-11-14T14:40:10.956717+05:30",
  "calls_total": 407,
  "calls_active": 0,
  "calls_by_status": {"busy": 52, "completed": 222, "failed": 25, "no_answer": 108},
  "violation_count": 0,
  "violations_by_type": {},
  "violations": [],
  "max_concurrency_seen": {"acme_insurance": 4, "zen_retail": 3},
  "callback_lateness_minutes": {"count": 64, "p50": 0.9, "p90": 6.0, "max": 27.0},
  "webhooks": {"delivered": 424, "connect_errors": 3, "lost": 14, "duplicates": 31}
}
```

Zero violations, peak concurrency exactly at both caps, nothing left active at exit.
`compare` on the same run: 200 leads, 0 mismatches. `final_state.csv` has 200 rows — 139
`completed`, 60 `exhausted`, 1 `dnd_blocked`.

The kill landed with three calls in flight, and startup recovery found
`{active: 2, dialing: 1}`. The `dialing` row is the interesting one: its POST was in
flight when the process died, so its `request_id` was looked up, found already ended, and
its result applied. No second call, no lost attempt.

The provider's totals and my journal close against each other from both sides:

| Check | Provider | My journal |
| --- | --- | --- |
| Calls placed | `calls_total` 407 | 390 applied from webhooks + 17 recovered by lookup |
| Webhook deliveries | `delivered` 424 | 390 applied + 34 recognised as duplicates |
| Results I fetched myself | `lost` 14 + `connect_errors` 3 | `lost_webhook_recovered` 17 |

The third row is where the `kill -9` shows up: those three connect errors are webhooks the
provider tried to deliver while the process was down. From my side they are
indistinguishable from a lost webhook, and the same sweeper recovers both — which is why
my count is 17, not 14.

## If I had another day

1. Wake the loop on webhook arrival instead of a fixed tick, and sleep only to the next
   due event.
2. Derive the pre-close cutoff from measured POST latency instead of a fixed 60 seconds.
3. Scale toward 1M leads a day: Postgres with `FOR UPDATE SKIP LOCKED`, partitioned
   attempt and journal tables, and a central concurrency broker — same `request_id` fence.
4. Automate the `kill -9` drill in CI.
