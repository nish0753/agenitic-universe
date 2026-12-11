# AI Workflow Rules

## Approach

Build incrementally, spec-first. `project-overview.md` says what, `architecture.md`
says how, `progress-tracker.md` says when and where things stand. Implement against
them; do not infer or invent behaviour. The candidate must defend and live-extend this
code in a 45-minute interview, so prefer obvious code over clever abstractions.

## Pre-flight Protocol

**Before every step** in `progress-tracker.md`, post the following, then **stop and wait for a go-ahead**:

1. What will be built (2–3 sentences).
2. Which problem it solves — the specific R1–R9, failure mode or spec clause, and what
   breaks without it.
3. Files to create or change.
4. The done-test to run and the output to expect.
5. Uncertainties and assumptions.

**Before every module/file within a step**, post two lines (what it does, what it
solves) and wait. If told "continue without asking", finish that step without stopping.

## Scoping Rules

- One step per session. After the done-test, show the result and stop.
- Never write code for a later step "while you're here".
- If a done-test fails, do not move on and do not widen scope: report what failed and
  the suspected cause.

## When to Split Work

Split a step if it combines:

- Pure domain logic and I/O (DB, HTTP, asyncio) in one change.
- Dial-path changes and webhook/resolver changes that cannot be tested separately.
- Behaviour not yet written down in `project-overview.md` or `architecture.md`.

If a change cannot be verified end to end quickly, the scope is too broad — split it.

## Handling Missing Requirements

- Do not invent behaviour not defined in the context files.
- If ambiguous, resolve it in the relevant context file (and the Ambiguities table)
  before implementing.
- If missing, add it to Open Questions in `progress-tracker.md` and ask.
- If the provider source contradicts a "verified fact", say so explicitly.

## Protected Files

Never modify (graded against the originals):

- Everything in `assignment-a-data/`, `assignment-b-workflow/` (incl. `mock_telephony/`
  and `fixtures/`), `docs/GLOSSARY.md`, `README.md`, `docker-compose.yml`, `.gitignore`.
- `requirements.txt`: append our dependencies only; never edit existing lines.
- `SUBMISSION.md`, `AI_USAGE.md`: filled in only at step 8.

## Keeping Docs in Sync

- Update the relevant context file when architecture, schema, conventions or scope change.
- Append to `notes/ai_log.md` every session: what Claude generated, what the user
  decided or wrote, and anything of Claude's the user rejected.

## Before Moving to the Next Unit

1. The step's done-test passes, and its output has been shown to the user.
2. No invariant in `architecture.md` was violated (in particular: no POST without a
   committed row, no stored counters, no wall-clock business times, `domain/` has no I/O).
3. `pytest` passes offline.
4. `progress-tracker.md` and `notes/ai_log.md` are updated.
5. For steps 3–6: `python -m solution.tools.compare` reports `violation_count 0` and 0
   mismatches, and the exit summary shows `provider_violations: 0`.
