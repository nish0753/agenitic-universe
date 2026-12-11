"""Claim serially, dial concurrently.

claim_and_dial (one pass, under the DB lock):
    open campaigns + tenants with room      (computed once per pass)
    claimable_leads                         (SQL PRE-FILTER, not the authority)
    for each candidate:
        claim_attempt                       (view re-derived + gate + row + COMMIT = fence)
        create_task(post_and_record)        (not awaited: the provider may sleep 2 s)
        stop early once no tenant has room

post_and_record (a task, after the fence):
    POST /v1/calls  ->  typed outcome  ->  record_post_outcome under the lock
"""
from __future__ import annotations

import asyncio
import sqlite3

from solution.domain.models import Rules
from solution.domain.windows import can_start
from solution.provider.outcomes import Accepted, NotPlaced, PlaceOutcome, Rejected, Unknown
from solution.runtime.context import EXIT_FATAL, EXIT_STRICT, Runtime
from solution.runtime.corrections import correct_now, follow_up
from solution.store.queries import (
    LIVE_SQL, build_lead_view, claimable_leads, tenant_inflight_counts,
)
from solution.store.writes import claim_attempt, record_post_outcome


def open_campaigns(rules: Rules, now) -> list[str]:
    return [cid for cid, c in rules.campaigns.items() if can_start(now, c, rules)]


def tenants_with_room(conn: sqlite3.Connection, rules: Rules, holds: dict | None = None,
                      now=None) -> list[str]:
    """Tenants below max_concurrent_calls and not on a correction hold."""
    inflight = tenant_inflight_counts(conn)
    holds = holds or {}
    return [tid for tid, t in rules.tenants.items()
            if inflight.get(tid, 0) < t.max_concurrent_calls
            and not (tid in holds and now is not None and now < holds[tid])]


def is_done(conn: sqlite3.Connection) -> bool:
    """Exit condition (conjunctive): every lead final AND no attempt live."""
    open_leads = conn.execute(
        "SELECT COUNT(*) FROM leads WHERE state NOT IN ('completed','exhausted','dnd_blocked')").fetchone()[0]
    live = conn.execute(f"SELECT COUNT(*) FROM attempts WHERE status IN {LIVE_SQL}").fetchone()[0]
    return open_leads == 0 and live == 0


async def claim_and_dial(ctx: Runtime) -> int:
    """One claim pass. Returns how many attempts were claimed (and POSTs fired)."""
    now = ctx.sim_now()
    opened = open_campaigns(ctx.rules, now)
    if not opened:
        return 0
    claimed = 0
    async with ctx.lock:
        room = tenants_with_room(ctx.conn, ctx.rules, ctx.tenant_hold_until, now)
        for campaign_id, lead_id in claimable_leads(ctx.conn, now, opened, room, ctx.rules):
            claim = claim_attempt(ctx.conn, campaign_id, lead_id, ctx.rules, now)
            if claim.request_id is None:
                continue  # gate said no (phone live, DND, tenant filled mid-pass, ...)
            claimed += 1
            ctx.log.info("attempt_claimed", request_id=claim.request_id, campaign_id=campaign_id,
                         lead_id=lead_id, attempt_no=claim.attempt_no)
            fire_post(ctx, claim.request_id, campaign_id, lead_id, claim.phone)
            if not set(room) & set(tenants_with_room(ctx.conn, ctx.rules, ctx.tenant_hold_until, now)):
                break
    return claimed


def fire_post(ctx: Runtime, request_id: str, campaign_id: str, lead_id: str, phone: str) -> None:
    """Send the POST in a task. Caller guarantees a COMMITTED `dialing` row for request_id."""
    ctx.inflight.add(request_id)
    task = asyncio.create_task(post_and_record(ctx, request_id, campaign_id, lead_id, phone))
    ctx.tasks.add(task)

    def done(t: asyncio.Task) -> None:
        ctx.tasks.discard(t)
        ctx.inflight.discard(request_id)
        if not t.cancelled() and t.exception() is not None:
            # The row stays `dialing`; the resolver (step 4) settles it. Never lost.
            ctx.log.error("post_task_failed", request_id=request_id, campaign_id=campaign_id,
                          lead_id=lead_id, error=repr(t.exception()))
    task.add_done_callback(done)


async def post_and_record(ctx: Runtime, request_id: str, campaign_id: str, lead_id: str,
                          phone: str) -> PlaceOutcome:
    payload = dict(request_id=request_id, campaign_id=campaign_id, lead_id=lead_id, phone=phone,
                   callback_url=ctx.callback_url)
    outcome = await ctx.client.place_call(**payload)
    violation = isinstance(outcome, Rejected) and outcome.is_violation
    correction = None
    async with ctx.lock:
        now = ctx.sim_now()
        moved = record_post_outcome(ctx.conn, request_id, outcome, now, ctx.rules)
        strict_dump = _dump(ctx, campaign_id, lead_id) if violation and ctx.strict else None  # pre-correction
        if violation:
            # Same lock hold as the record: no claim can slip in before our gates are fixed.
            correction = correct_now(ctx, outcome, campaign_id, lead_id, now)

    ids = dict(request_id=request_id, campaign_id=campaign_id, lead_id=lead_id)
    if isinstance(outcome, Accepted):
        ctx.log.info("attempt_accepted", **ids, call_sid=outcome.call_sid,
                     http_status=outcome.http_status, moved=moved)
    elif isinstance(outcome, NotPlaced):
        ctx.log.warning("attempt_not_placed", **ids, http_status=outcome.http_status)
    elif isinstance(outcome, Unknown):
        ctx.log.warning("attempt_unknown", **ids, http_status=outcome.http_status, reason=outcome.reason)
    elif isinstance(outcome, Rejected):
        ctx.log.error("provider_rejection", **ids, error=outcome.error, detail=outcome.detail,
                      http_status=outcome.http_status, violation=outcome.is_violation,
                      request=payload, response=outcome.body,
                      correction=correction.action if correction else None,
                      correction_data=correction.data if correction else None)
        if not outcome.is_violation:
            # unknown_lead / 400s: a fixtures or client bug no retry can fix.
            ctx.abort(EXIT_FATAL, f"provider_{outcome.error}", **ids)
        elif strict_dump is not None:
            ctx.abort(EXIT_STRICT, f"violation:{outcome.error}", **ids, state=strict_dump)
        if correction is not None and correction.follow_up:
            await follow_up(ctx, correction, campaign_id, lead_id)
    return outcome


def _dump(ctx: Runtime, campaign_id: str, lead_id: str) -> dict:
    """What we believed at the moment of a violation (for --strict)."""
    view = build_lead_view(ctx.conn, campaign_id, lead_id, ctx.rules)
    lead = ctx.conn.execute("SELECT * FROM leads WHERE campaign_id = ? AND lead_id = ?",
                            (campaign_id, lead_id)).fetchone()
    attempts = ctx.conn.execute("SELECT * FROM attempts WHERE campaign_id = ? AND lead_id = ?"
                                " ORDER BY attempt_no", (campaign_id, lead_id)).fetchall()
    return {"lead": dict(lead), "attempts": [dict(a) for a in attempts], "view": view.__dict__,
            "tenant_inflight": tenant_inflight_counts(ctx.conn)}
