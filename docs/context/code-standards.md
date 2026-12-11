# Code Standards

## Commands

All from the repo root unless noted.

| Task | Command |
|---|---|
| Install | `python -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt` (includes `tzdata`, so `ZoneInfo("Asia/Kolkata")` works without a system tz database) |
| Mock provider | `cd assignment-b-workflow && python -m mock_telephony [--failure-scale 0] [--speed 1200] [--seed N]` |
| Run (resume after crash) | `python -m solution.main` |
| Run (fresh provider run) | `python -m solution.main --reset` |
| Run (dev, abort on first violation-class rejection) | `python -m solution.main --strict` |
| Compare with provider | `python -m solution.tools.compare` |
| Test (all) | `pytest` |
| Test (one) | `pytest solution/tests/test_windows.py::test_name` |
| Keep logs | `python -m solution.main \| tee run.log` |
| Lint / format | none |
| Build | none |

The documented run command is always the Python process itself, never a shell wrapper,
so `kill -9` lands on the process that holds the state.

## General

- Obvious over clever; every business rule readable aloud.
- Every business parameter comes from `campaigns.json` via `config.py`; operational
  tunables live in one `Settings` dataclass. No magic numbers in logic.
- Fix root causes in gates; never rely on the provider rejecting something.

## Python

- 3.11+, type hints on public functions, `dataclass(frozen=True)` for config and
  domain values, `StrEnum` for statuses.
- Times: `datetime` with tzinfo, IST for comparisons; persisted as ISO-8601 strings
  of **sim** time. Never call `datetime.now()` / `time.time()` outside the clock module
  and the real-time quiet-period/watchdog checks.
- `domain/` imports nothing from `store/`, `provider/`, `runtime/`, `asyncio`,
  `sqlite3`, `httpx`, `logging` or `time`.

## FastAPI / asyncio

- Webhook route reads the **raw body**, verifies HMAC with `hmac.compare_digest`, then
  parses. Replies fast; never awaits the provider. Tested with a body signed over
  differently formatted JSON (must be rejected): proves the check is over raw bytes.
- Every route touching the DB is **`async def`**. FastAPI runs plain `def` routes in a
  worker thread, and the SQLite connection (default `check_same_thread=True`) would raise
  `ProgrammingError`. uvicorn runs inside our own event loop (`Server.serve()` as a task).
- Tests drive the app in-loop with `httpx.ASGITransport` and fake the provider with
  `httpx.MockTransport`; never FastAPI's `TestClient` (it runs the app in another thread).
- All DB writes go through the single `asyncio.Lock`; never `await` network I/O while
  holding it.
- Provider POSTs are fired with `asyncio.create_task`; keep task references so they
  are not garbage-collected.

## Interfaces (API / CLI / jobs)

- CLI flags: `--reset`, `--strict`, `--out PATH`, `--db PATH`, `--provider URL`,
  `--port 8200`.
- `GET /status` and the progress log line share one payload builder.
- Provider client returns typed outcomes (`Accepted`, `NotPlaced`, `Unknown`,
  `Rejected(error, detail, http_status, body)`), never raw responses, to the runtime.
- Classify rejections by the body's `error` field, never by HTTP status. Parse both
  shapes: `{"error", "detail"}` (from `reject()`) and `{"detail": {"error", …}}` (from
  `HTTPException`).

## Data and Storage

- SQLite at `data/dispatcher.sqlite` (lock `data/dispatcher.sqlite.lock`): every
  sidecar is gitignored. Never name it `*.db` (`-wal`/`-shm` would not be ignored).
- Opened with `journal_mode=WAL`, `synchronous=FULL`, `foreign_keys=ON`,
  `isolation_level=None`; all writes through the `transaction()` helper
  (`BEGIN IMMEDIATE … COMMIT`). Never rely on Python's implicit transactions.
- Sim times go to and from SQLite only through `store.times.to_db` / `from_db` (fixed
  IST microsecond format) — **including query parameters**. Never pass a raw
  `datetime` or a bare `isoformat()` string to a query.
- Every count we report comes from `journal`; write the journal row in the same
  transaction as the state change it describes.
- A counter may live in memory only if it is never reported as a run total.
- All SQL lives in `store/`. Status transitions are conditional updates
  (`… WHERE status IN (…)`) so they can only move forward.
- Never store a counter; derive from `attempts`. Clock params are never persisted.

## Logging

- One JSON object per line on stdout; no log files.
- Fields on every line: `ts` (real), `sim_now`, `level`, `event`; plus `request_id`,
  `campaign_id`, `lead_id` whenever an attempt or lead is involved.
- Log transitions only (attempt status, lead state, webhook outcome, resolver verdict),
  never per tick. `blocked_by` counts go in the progress line (every 30 sim min).
- Violation-class rejection → ERROR with full request, `error` and `detail` verbatim,
  and the correction applied.

## Testing

- `pytest` passes with no network and no mock: fake clock + fake provider.
- Must-have coverage: window maths (incl. regulatory intersection, day rollover,
  start cutoff), next eligible time, priority ordering, result → transition table,
  precedence, gate `blocked_by`, every resolver branch, webhook idempotency/signature.
- Integration runs against the real mock are manual done-tests, not pytest.

## File Organization

- `solution/domain/` — pure rules (no I/O).
- `solution/store/` — schema, pragmas, loader, queries.
- `solution/provider/` — httpx client, signature verification.
- `solution/runtime/` — loop, webhook route, status, lock, logger, CSV writer, watchdog.
- `solution/tools/` — `compare.py`.
- `solution/tests/` — offline tests.
- `notes/ai_log.md` — running AI-usage log.
- `docs/context/` — these context docs.
