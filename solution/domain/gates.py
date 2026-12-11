"""May this lead be dialled right now? (R1-R4, R8 at claim time). Pure.

The caller builds a LeadView from the database -- every count re-derived from the
attempts table at the moment of the claim, never cached -- and asks for the first gate
that blocks. None means "claim it". Because claims are serial, the caller re-derives
the view (in particular tenant_inflight) after each claim in the same pass.

Gate order: cheapest and most permanent reasons first, so `blocked_by` counts in the
progress line read sensibly ("waiting for the window" before "tenant is full").
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from .models import FINAL_STATES, LeadState, Rules
from .windows import can_start


class Gate(StrEnum):
    FINAL = "final"            # lead is completed / exhausted / dnd_blocked      (R7, R9)
    NOT_READY = "not_ready"    # retry wait or callback time not reached yet      (R5, R6)
    WINDOW = "window"          # outside campaign ∩ regulatory window, or cutoff  (R1)
    ATTEMPTS = "attempts"      # attempts_used >= max_attempts                    (R4)
    LEAD_LIVE = "lead_live"    # this lead already has a live attempt             (at-most-once)
    DND = "dnd"                # phone is DND in any campaign                     (R8)
    PHONE_LIVE = "phone_live"  # another lead on this phone has a live call       (R3)
    TENANT = "tenant"          # tenant at max_concurrent_calls                   (R2)


@dataclass(frozen=True)
class LeadView:
    """A snapshot of one lead and the live state around it, derived from the DB."""

    campaign_id: str
    lead_id: str
    state: LeadState
    ready_at: datetime | None
    attempts_used: int          # dialing/unknown/active/ended -- NOT accepted_attempts
    lead_has_live_call: bool
    phone_is_dnd: bool
    phone_has_live_call: bool   # any campaign
    tenant_inflight: int        # live attempts across all of the tenant's campaigns


def first_blocking_gate(view: LeadView, now: datetime, rules: Rules) -> Gate | None:
    """The first gate that blocks dialling `view` at sim instant `now`, or None."""
    campaign = rules.campaign(view.campaign_id)
    tenant = rules.tenant_of(view.campaign_id)

    if view.state in FINAL_STATES:
        return Gate.FINAL
    if view.ready_at is not None and now < view.ready_at:
        return Gate.NOT_READY
    if not can_start(now, campaign, rules):
        return Gate.WINDOW
    if view.attempts_used >= campaign.max_attempts:
        return Gate.ATTEMPTS
    if view.lead_has_live_call:
        return Gate.LEAD_LIVE
    if view.phone_is_dnd:
        return Gate.DND
    if view.phone_has_live_call:
        return Gate.PHONE_LIVE
    if view.tenant_inflight >= tenant.max_concurrent_calls:
        return Gate.TENANT
    return None


REPOST_GATES = (Gate.FINAL, Gate.NOT_READY, Gate.WINDOW, Gate.DND)


def repost_blocking_gate(view: LeadView, now: datetime, rules: Rules) -> Gate | None:
    """Gates for re-POSTing an ambiguous row with its SAME request_id (resolver branch 3).

    Only FINAL, NOT_READY, WINDOW and DND apply. The row being re-sent already holds
    the lead's live slot, the phone, the tenant slot and its attempt number, so
    LEAD_LIVE / PHONE_LIVE / TENANT / ATTEMPTS would always block on the row's own hold:
    calling first_blocking_gate here would return LEAD_LIVE for every row, forever.
    """
    campaign = rules.campaign(view.campaign_id)
    if view.state in FINAL_STATES:
        return Gate.FINAL
    if view.ready_at is not None and now < view.ready_at:
        return Gate.NOT_READY
    if not can_start(now, campaign, rules):
        return Gate.WINDOW
    if view.phone_is_dnd:
        return Gate.DND
    return None
