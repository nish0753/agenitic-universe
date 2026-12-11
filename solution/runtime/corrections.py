"""Rejection corrections: one gate bug costs ONE violation, never a cascade.

By the time a violation-class rejection arrives the violation is recorded and permanent;
this is damage limitation. Each `detail` carries the provider's ground truth about the
state we got wrong; the correction makes OUR gates block for the right reason, so the
next tick sends nothing violating (ruling: verified per kind in tests).

Two phases, so the claim loop can never slip in between rejection and correction:
  correct_now  synchronous, called by post_and_record INSIDE the same lock hold as
               record_post_outcome. Local corrections finish here; lookup-based ones put a
               provisional hold on the lead (or phone) here.
  follow_up    the lookups (network, lock released between them), for
               concurrent_dial_same_phone / dial_after_terminal / max_attempts_exceeded.

`detail` is free text (server.py reject()). A detail we cannot parse falls back to a
conservative hold (now + correction_hold_sim_s) and an ERROR -- never to "no change".
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import httpx

from solution.domain.models import LeadState
from solution.domain.windows import effective_open
from solution.provider.client import ProviderError
from solution.provider.outcomes import Rejected
from solution.runtime.context import Runtime
from solution.runtime.webhook import parse_result
from solution.store.queries import LIVE_SQL, tenant_inflight_counts
from solution.store.writes import (
    force_final, hold_lead, record_dnd_phone, resolve_adopt_active, resolve_adopt_ended,
)

PHONE_HOLDER = "phone_holder"
RELOOKUP_LEAD = "relookup_lead"


@dataclass
class Correction:
    error: str
    action: str
    follow_up: str | None = None
    data: dict = field(default_factory=dict)


# --------------------------------------------------------------------------- parsing (pure)
def parse_time(detail, key: str) -> datetime | None:
    """`key=<iso>` anywhere in a free-text detail -> aware datetime, else None."""
    m = re.search(rf"\b{re.escape(key)}=([0-9T:+\-.]+)", str(detail or ""))
    if not m:
        return None
    try:
        t = datetime.fromisoformat(m.group(1).rstrip(","))
    except ValueError:
        return None
    return t if t.tzinfo is not None else None


def parse_int(detail, key: str) -> int | None:
    m = re.search(rf"\b{re.escape(key)}=(\d+)", str(detail or ""))
    return int(m.group(1)) if m else None


def parse_call_sid(detail) -> str | None:
    m = re.search(r"active call (\S+)", str(detail or ""))
    return m.group(1) if m else None


# --------------------------------------------------------------------------- phase 1
def correct_now(ctx: Runtime, rej: Rejected, campaign_id: str, lead_id: str, now: datetime) -> Correction:
    """Caller holds ctx.lock and has just recorded the rejection."""
    conn, rules = ctx.conn, ctx.rules
    fallback = now + timedelta(seconds=ctx.settings.correction_hold_sim_s)
    campaign = rules.campaign(campaign_id)

    def hold(until: datetime, action: str, **data) -> Correction:
        hold_lead(conn, campaign_id, lead_id, until)
        return Correction(rej.error, action, data={"ready_at": until.isoformat(), **data})

    def unparsed() -> Correction:
        return hold(fallback, "fallback_hold_unparsed_detail")

    if rej.error == "retry_too_early":
        earliest = parse_time(rej.detail, "earliest")
        return hold(earliest, "ready_at_from_earliest") if earliest else unparsed()

    if rej.error == "callback_too_early":
        cb = parse_time(rej.detail, "callback_at")
        if cb is None:
            return unparsed()
        opens = effective_open(cb, campaign, rules)
        return hold(opens, "ready_at_from_callback_at") if opens else hold(fallback, "fallback_hold_no_window")

    if rej.error == "outside_calling_window":
        theirs = parse_time(rej.detail, "sim_now")
        if theirs is None:
            return unparsed()
        gap_s = round((now - theirs).total_seconds(), 3)
        opens = effective_open(theirs, campaign, rules)
        if opens is None or opens <= now:
            # We think the window is open at a time they say it is shut: our window maths
            # or clock is wrong. Don't trust either; wait.
            return hold(fallback, "fallback_hold_window_disagreement", clock_gap_sim_s=gap_s)
        return hold(opens, "ready_at_from_their_sim_now", clock_gap_sim_s=gap_s)

    if rej.error == "tenant_concurrency_exceeded":
        tenant = rules.tenant_of(campaign_id).tenant_id
        ctx.tenant_hold_until[tenant] = max(ctx.tenant_hold_until.get(tenant, fallback), fallback)
        return Correction(rej.error, "tenant_hold", data={
            "tenant_id": tenant, "theirs_active": parse_int(rej.detail, "active"),
            "theirs_max": parse_int(rej.detail, "max"),
            "ours_active": tenant_inflight_counts(conn).get(tenant, 0), "until": fallback.isoformat()})

    if rej.error == "concurrent_dial_same_phone":
        phone = _phone(conn, campaign_id, lead_id)
        held = [hold_lead(conn, cid, lid, fallback) for cid, lid in _leads_on_phone(conn, phone)]
        return Correction(rej.error, "phone_hold_then_find_holder", PHONE_HOLDER,
                          data={"call_sid": parse_call_sid(rej.detail), "leads_held": sum(held),
                                "until": fallback.isoformat()})

    if rej.error == "dnd_violation":
        phone = _phone(conn, campaign_id, lead_id)
        settled = record_dnd_phone(conn, phone, now, rules)
        return Correction(rej.error, "dnd_recorded_and_fanned_out",
                          data={"leads_settled": [f"{c}:{l}" for c, l in settled]})

    if rej.error in ("dial_after_terminal", "max_attempts_exceeded"):
        c = hold(fallback, "provisional_hold_then_relookup")
        c.follow_up = RELOOKUP_LEAD
        return c

    return hold(fallback, "fallback_hold_unknown_error")


# --------------------------------------------------------------------------- phase 2
async def follow_up(ctx: Runtime, corr: Correction, campaign_id: str, lead_id: str) -> None:
    if corr.follow_up == PHONE_HOLDER:
        await _find_phone_holder(ctx, corr)
    elif corr.follow_up == RELOOKUP_LEAD:
        await _relookup_lead(ctx, campaign_id, lead_id)
        async with ctx.lock:
            _settle_after_relookup(ctx, corr.error, campaign_id, lead_id)


async def _find_phone_holder(ctx: Runtime, corr: Correction) -> None:
    sid = corr.data.get("call_sid")
    try:
        call = await ctx.client.get_call(sid) if sid else None
    except (httpx.HTTPError, ProviderError) as exc:
        ctx.log.error("correction_lookup_failed", error=corr.error, call_sid=sid, detail=repr(exc))
        return
    if call is None:
        ctx.log.error("correction_holder_unknown", error=corr.error, call_sid=sid)
        return
    await _adopt(ctx, call["request_id"], call, reason="holder_of_phone")


async def _relookup_lead(ctx: Runtime, campaign_id: str, lead_id: str) -> None:
    """Every attempt of this lead the provider might know better than we do."""
    async with ctx.lock:
        rids = [r["request_id"] for r in ctx.conn.execute(
            "SELECT request_id, status FROM attempts WHERE campaign_id = ? AND lead_id = ?"
            " AND status IN ('dialing','unknown','not_placed') ORDER BY attempt_no",
            (campaign_id, lead_id)) if not (r["status"] == "dialing" and r["request_id"] in ctx.inflight)]
    for rid in rids:
        try:
            call = await ctx.client.lookup(rid)
        except (httpx.HTTPError, ProviderError) as exc:
            ctx.log.error("correction_lookup_failed", request_id=rid, detail=repr(exc))
            continue
        if call is not None:
            await _adopt(ctx, rid, call, reason="relookup_after_rejection")


async def _adopt(ctx: Runtime, rid: str, call: dict, reason: str) -> None:
    """The provider has this request_id: adopt it, even from `not_placed` (a wrongly
    trusted 404 -- exactly what these rejections are the signature of)."""
    now = ctx.sim_now()
    async with ctx.lock:
        try:
            if call.get("state") == "ended" and call.get("result"):
                r = resolve_adopt_ended(ctx.conn, rid, parse_result(call["result"]), call.get("call_sid"),
                                        now, ctx.rules, reason, include_not_placed=True)
            else:
                r = resolve_adopt_active(ctx.conn, rid, call["call_sid"], now, reason, include_not_placed=True)
        except sqlite3.IntegrityError as exc:  # a structural index refused: report, don't crash
            ctx.log.error("correction_adopt_refused", request_id=rid, detail=str(exc))
            return
    ctx.log.error("correction_adopted", request_id=rid, outcome=r.outcome, moved=r.moved, reason=reason)


def _settle_after_relookup(ctx: Runtime, error: str, campaign_id: str, lead_id: str) -> None:
    """If the lookups explained it, the recovered results already set the state. If not,
    the provider is the authority on "never dial this lead again": make it final.
    A lead with a live call (just adopted) is left for that call's result."""
    conn = ctx.conn
    live = conn.execute(f"SELECT EXISTS (SELECT 1 FROM attempts WHERE campaign_id = ? AND lead_id = ?"
                        f" AND status IN {LIVE_SQL})", (campaign_id, lead_id)).fetchone()[0]
    if live:
        return
    target = LeadState.COMPLETED if error == "dial_after_terminal" else LeadState.EXHAUSTED
    if force_final(conn, campaign_id, lead_id, target):
        ctx.log.error("correction_forced_final", campaign_id=campaign_id, lead_id=lead_id,
                      error=error, state=target.value)


# --------------------------------------------------------------------------- helpers
def _phone(conn: sqlite3.Connection, campaign_id: str, lead_id: str) -> str:
    return conn.execute("SELECT phone FROM leads WHERE campaign_id = ? AND lead_id = ?",
                        (campaign_id, lead_id)).fetchone()["phone"]


def _leads_on_phone(conn: sqlite3.Connection, phone: str) -> list[tuple[str, str]]:
    return [(r["campaign_id"], r["lead_id"]) for r in
            conn.execute("SELECT campaign_id, lead_id FROM leads WHERE phone = ?", (phone,))]
