"""Resolve ambiguous attempts: "was this request_id placed?"  (architecture.md, 404-trust rule)

Candidates: every `unknown` row, plus every `dialing` row whose POST is NOT in flight in
this process (ctx.inflight). After a restart the in-flight set is empty, so every
`dialing` row is an orphan -- recovery IS this function (step 5 calls it at startup).

Per row (lookup by request_id, never holding the lock across the network):
  1. 200            -> adopt: `active`, or `ended` + apply the result.
  2. 404, http_status set   -> the provider's handler returned: the 404 is final -> not_placed.
  3. 404, http_status NULL, repost gates pass -> re-arm the SAME request_id (`dialing`,
                       committed) and re-POST it; the provider dedups by request_id.
  4. 404, http_status NULL, repost gates fail -> re-POSTing would itself be a violation:
                       wait until (sim_now - dialed_at_sim)/speed > quiet_real_s, then not_placed.
                       Until then the row keeps its slot, phone and attempt.
A lookup that errors (timeout, 5xx) decides nothing: the row stays as it is, next pass retries.

sweep_active: lost webhooks. An `active` row older than sweep_after_sim_s (from
dialed_at_sim) is looked up; if the provider says it ended, its result is applied exactly
as a webhook would be (journal `lost_webhook_recovered`). A late real webhook is then a
harmless duplicate.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta

import httpx

from solution.provider.client import ProviderError
from solution.runtime.context import Runtime
from solution.runtime.dispatcher import fire_post
from solution.runtime.webhook import parse_result
from solution.store.db import transaction
from solution.store.queries import append_journal
from solution.store.times import from_db, to_db
from solution.store.writes import (
    AMBIGUOUS_SQL, Resolved, apply_result, prepare_repost, resolve_adopt_active, resolve_adopt_ended,
    resolve_mark_unknown, resolve_not_placed,
)

WAITING = "waiting"            # branch 4 inside the quiet period: nothing written
LOOKUP_FAILED = "lookup_failed"


def ambiguous_rows(ctx: Runtime) -> list[dict]:
    rows = ctx.conn.execute(
        f"SELECT request_id, campaign_id, lead_id, status, http_status, dialed_at_sim"
        f" FROM attempts WHERE status IN {AMBIGUOUS_SQL} ORDER BY dialed_at_sim").fetchall()
    return [dict(r) for r in rows if not (r["status"] == "dialing" and r["request_id"] in ctx.inflight)]


def quiet_period_over(ctx: Runtime, dialed_at: datetime, now: datetime) -> bool:
    return (now - dialed_at).total_seconds() / ctx.speed > ctx.settings.quiet_real_s


async def resolve_ambiguous(ctx: Runtime) -> Counter:
    """One pass over every ambiguous row. Returns outcome counts (for tests and logs)."""
    async with ctx.lock:
        rows = ambiguous_rows(ctx)
    outcomes: Counter = Counter()
    for row in rows:
        outcomes[await resolve_one(ctx, row)] += 1
    return outcomes


async def resolve_one(ctx: Runtime, row: dict) -> str:
    rid = row["request_id"]
    ids = dict(request_id=rid, campaign_id=row["campaign_id"], lead_id=row["lead_id"])

    if row["status"] == "dialing":  # orphan: nobody is waiting on its POST
        async with ctx.lock:
            resolve_mark_unknown(ctx.conn, rid, ctx.sim_now(), "orphaned_dialing")

    try:
        call = await ctx.client.lookup(rid)
    except (httpx.HTTPError, ProviderError) as exc:
        ctx.log.warning("resolve_lookup_failed", **ids, error=repr(exc))
        return LOOKUP_FAILED

    now = ctx.sim_now()
    async with ctx.lock:
        if call is not None:
            if call.get("state") == "ended" and call.get("result"):
                r = resolve_adopt_ended(ctx.conn, rid, parse_result(call["result"]), call.get("call_sid"),
                                        now, ctx.rules, "lookup_200_ended")
            else:
                r = resolve_adopt_active(ctx.conn, rid, call["call_sid"], now, "lookup_200_active")
            return _logged(ctx, r, ids, call_sid=call.get("call_sid"))

        if row["http_status"] is not None:
            r = resolve_not_placed(ctx.conn, rid, now, ctx.rules, "lookup_404_trusted")
            return _logged(ctx, r, ids, http_status=row["http_status"])

        r = prepare_repost(ctx.conn, rid, now, ctx.rules, "lookup_404_unparsed")
        if r.moved:
            fire_post(ctx, rid, row["campaign_id"], row["lead_id"], r.phone)  # row committed above
            return _logged(ctx, r, ids)
        if r.blocked_by is None:
            return _logged(ctx, r, ids)  # row stopped being ambiguous meanwhile: nothing to do

        if quiet_period_over(ctx, from_db(row["dialed_at_sim"]), now):
            r = resolve_not_placed(ctx.conn, rid, now, ctx.rules, f"quiet_period_over:{r.blocked_by.value}")
            return _logged(ctx, r, ids)
    return WAITING


def _logged(ctx: Runtime, r: Resolved, ids: dict, **fields) -> str:
    if r.moved:
        ctx.log.info("ambiguous_resolved", **ids, outcome=r.outcome, **fields)
        return r.outcome
    return f"noop_{r.outcome}"


# --------------------------------------------------------------------------- sweeper
RECOVERED = "recovered"
STILL_ACTIVE = "still_active"
NOT_FOUND = "not_found"
ALREADY_ENDED = "already_ended"


def stale_active_rows(ctx: Runtime, now: datetime) -> list[dict]:
    cutoff = to_db(now - timedelta(seconds=ctx.settings.sweep_after_sim_s))
    return [dict(r) for r in ctx.conn.execute(
        "SELECT request_id, campaign_id, lead_id, call_sid, dialed_at_sim FROM attempts"
        " WHERE status = 'active' AND dialed_at_sim <= ? ORDER BY dialed_at_sim", (cutoff,))]


async def sweep_active(ctx: Runtime) -> Counter:
    """One pass: recover results for calls whose webhook never came."""
    now = ctx.sim_now()
    async with ctx.lock:
        rows = stale_active_rows(ctx, now)
    outcomes: Counter = Counter()
    for row in rows:
        outcomes[await sweep_one(ctx, row)] += 1
    return outcomes


async def sweep_one(ctx: Runtime, row: dict) -> str:
    rid = row["request_id"]
    ids = dict(request_id=rid, campaign_id=row["campaign_id"], lead_id=row["lead_id"])
    try:
        call = await ctx.client.lookup(rid)
    except (httpx.HTTPError, ProviderError) as exc:
        ctx.log.warning("sweep_lookup_failed", **ids, error=repr(exc))
        return LOOKUP_FAILED
    if call is None:
        # We hold a 201 for this request_id; the provider denying it is a contradiction.
        ctx.log.warning("sweep_not_found", **ids, call_sid=row["call_sid"])
        return NOT_FOUND
    if call.get("state") != "ended" or not call.get("result"):
        return STILL_ACTIVE

    now = ctx.sim_now()
    result = parse_result(call["result"])
    async with ctx.lock:
        applied = apply_result(ctx.conn, rid, result, call.get("call_sid"), now, ctx.rules, source="sweeper")
    if applied.outcome != "applied":
        return ALREADY_ENDED  # the webhook landed while we were looking
    age_min = round((now - from_db(row["dialed_at_sim"])).total_seconds() / 60, 1)
    ctx.log.warning("lost_webhook_recovered", **ids, status=result.status,
                    disposition=result.disposition, lead_state=applied.transition.state.value,
                    age_sim_min=age_min)
    return RECOVERED


async def resolve_and_sweep(ctx: Runtime) -> Counter:
    """The loop's first act each cadence: settle ambiguous rows, then recover lost webhooks."""
    outcomes = await resolve_ambiguous(ctx)
    outcomes.update(await sweep_active(ctx))
    return outcomes


async def startup_recovery(ctx: Runtime) -> Counter:
    """The one recovery pass at startup; the normal loop reuses resolve_and_sweep."""
    async with ctx.lock:
        found = {
            status: ctx.conn.execute(
                "SELECT COUNT(*) FROM attempts WHERE status = ?", (status,)
            ).fetchone()[0]
            for status in ("dialing", "unknown", "active")
        }
    outcomes = await resolve_and_sweep(ctx)
    async with ctx.lock:
        with transaction(ctx.conn):
            append_journal(ctx.conn, ctx.sim_now(), "recovery_pass",
                           detail={"rows_found": found, "outcomes": dict(outcomes)})
    ctx.log.info("startup_recovery", **found, outcomes=dict(outcomes))
    return outcomes
