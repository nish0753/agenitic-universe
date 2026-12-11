# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Assignment **B** (Durable Campaign Dispatcher) of the Agentic Universe take-home. Spec of
record: `assignment-b-workflow/README.md`; the grader's real behaviour: `mock_telephony/server.py`.

**Before any implementation, read `docs/context/`** (project-overview = spec,
architecture, progress-tracker = plan, code-standards) **and follow `docs/context/ai-workflow-rules.md`**.

## Pre-flight rule
Before each plan step: post what / which problem (R1–R9 or failure mode) / files /
done-test + expected output / uncertainties, then **stop for a go-ahead**. Before each
module within a step: two lines (what, what it solves), then wait — unless told
"continue without asking". One step per session; nothing from later steps.

## The invariant
**No call is ever placed without a committed DB row naming its `request_id`.**
`request_id = "{campaign_id}:{lead_id}:{attempt_no}"`, derived, never random.

## Attempt statuses
`dialing` · `unknown` · `active` hold a slot and count as attempts; `ended` counts but
holds no slot; `not_placed` neither. `not_placed` is the one non-forward status: it is
re-armed to `dialing` with the **same** `request_id`, resetting `dialed_at_sim` and
clearing `http_status`. On restart `dialing` and `unknown` are resolved identically —
recovery *is* the resolver.

**Never add a try counter to `request_id`.** A second insert for the same
`(campaign_id, lead_id, attempt_no)` is correctly blocked by the key; re-arm the row,
never mint a new key — if the earlier try *was* placed, a new key makes a second call
(a real 409/429). New row only for a new `attempt_no`, after the previous one is `ended`.

## Standing rules
- All times are **sim time** (provider clock); clock params fetched fresh, never persisted.
- Never store a counter — derive from `attempts`; reported totals only from `journal` (row
  in the same txn as its change). Times via `store.times.to_db`. DB routes are `async def`.
- Never let the provider enforce a rule: every violation-class rejection is my bug.
  Classify by body `error`, never HTTP status; correct from `detail`, never re-send.
- Claim serially (one loop, one `asyncio.Lock`), dial concurrently (`create_task`); never
  await network while holding the lock.
- `solution/domain/` has no I/O. Business rules come from `campaigns.json`.
- JSON log lines to stdout with `sim_now`, `request_id`, `campaign_id`, `lead_id`.
- Append to `notes/ai_log.md` each session (generated vs decided vs rejected).
- **Never modify provided files**: `assignment-*/`, `docs/GLOSSARY.md`, `README.md`,
  `.gitignore`, `docker-compose.yml`; `requirements.txt` append-only. Code goes in `solution/`.

## Layout
`solution/{domain,store,provider,runtime,tools,tests}`, `solution/main.py`, `docs/context/`, `notes/`.

## Commands
```bash
pip install -r requirements.txt
cd assignment-b-workflow && python -m mock_telephony --failure-scale 0   # mock (:8099)
python -m solution.main --reset      # fresh provider run (wipes DB + final_state.csv)
python -m solution.main              # resume after kill -9
python -m solution.main --strict     # dev: abort on first violation-class rejection
python -m solution.tools.compare     # diff final_state.csv vs /admin/leads + violations
pytest                               # offline; single: pytest solution/tests/test_x.py::test_y
```
