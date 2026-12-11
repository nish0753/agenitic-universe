"""When may a lead be dialled next, and who goes first (R5, R6). Pure.

- After no_answer / busy / failed: ready_at = provider's ended_at + retry_policy minutes.
- After callback_requested:        ready_at = provider's callback_at.
- Order among eligible leads:      due callbacks (0) > due retries (1) > fresh leads (2),
                                   then earliest ready_at, then campaign_id, lead_id.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .models import Campaign, CallResult, LeadState, Rules
from .windows import effective_open

PRIORITY: dict[LeadState, int] = {
    LeadState.CALLBACK_WAIT: 0,
    LeadState.RETRY_WAIT: 1,
    LeadState.PENDING: 2,
}

# Sorts before any real instant; used for fresh leads, which have no ready_at.
_EARLIEST = datetime.min.replace(tzinfo=timezone.utc)


def ready_at_after(result: CallResult, rules: Rules) -> datetime | None:
    """Earliest sim instant the lead may be dialled again, or None if the result
    sets no wait (a terminal disposition; transitions.py decides what that means)."""
    if result.disposition == rules.settings.callback_disposition:
        if result.callback_at is None:
            raise ValueError("callback_requested result without callback_at")
        return result.callback_at
    minutes = rules.retry.minutes_after(result.status)
    if minutes is None:
        return None
    return result.ended_at + timedelta(minutes=minutes)


def priority_key(state: LeadState, ready_at: datetime | None,
                 campaign_id: str, lead_id: str) -> tuple:
    """Sort key for eligible leads: lower sorts first."""
    if state not in PRIORITY:
        raise ValueError(f"lead in state {state!r} is not dialable")
    return (PRIORITY[state], ready_at or _EARLIEST, campaign_id, lead_id)


def next_dialable_at(ready_at: datetime | None, now: datetime,
                     campaign: Campaign, rules: Rules) -> datetime | None:
    """Earliest instant >= now when this lead's timing and its window both allow a start.

    = effective_open(max(ready_at, now)). Ignores slot/phone gates (those are live state).
    Used by the stall watchdog and for scheduling the next wake-up.
    """
    start_from = now if ready_at is None or ready_at <= now else ready_at
    return effective_open(start_from, campaign, rules)
