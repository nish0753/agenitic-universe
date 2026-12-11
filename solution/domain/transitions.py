"""What happens to a lead when one of its calls ends (R5-R9). Pure.

on_result checks, top to bottom -- and this ORDER IS the R9 precedence
completed > exhausted > dnd_blocked:

    1. terminal disposition (incl. `dnd` on THIS lead)   -> completed
    2. attempts_used >= max_attempts                     -> exhausted
    3. phone is DND (learned from another lead)          -> dnd_blocked
    4. callback_requested                                -> callback_wait at callback_at
    5. no_answer / busy / failed                         -> retry_wait at ended_at + wait

So `callback_requested` on the final allowed attempt lands on 2 (exhausted), and the
lead that answered `dnd` lands on 1 (completed); only OTHER leads on that phone become
dnd_blocked (on_phone_dnd).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .models import CallResult, LeadState, Rules, FINAL_STATES
from .scheduling import ready_at_after

UNRECOGNISED_RESULT = "unrecognised_result"


@dataclass(frozen=True)
class Transition:
    state: LeadState
    ready_at: datetime | None = None
    anomaly: str | None = None  # set only by the dead-code guard below


def _is_recognised(result: CallResult, rules: Rules) -> bool:
    s = rules.settings
    if result.disposition in s.terminal_dispositions:
        return True
    if result.disposition == s.callback_disposition:
        return result.callback_at is not None
    return result.disposition is None and rules.retry.minutes_after(result.status) is not None


def on_result(result: CallResult, attempts_used: int, max_attempts: int,
              phone_is_dnd: bool, rules: Rules) -> Transition:
    """New state for a lead whose call just ended.

    attempts_used counts this ended call (pessimistic count: dialing/unknown/active/ended).
    """
    # Guard that should never fire: the provider's disposition vocabulary is closed
    # (server.py:186). If it does, stop dialling the lead -- that cannot cause a violation,
    # always lets the run finish, and is contract-legal. The caller logs ERROR and counts it.
    if not _is_recognised(result, rules):
        return Transition(LeadState.COMPLETED, anomaly=UNRECOGNISED_RESULT)

    if result.disposition in rules.settings.terminal_dispositions:
        return Transition(LeadState.COMPLETED)
    if attempts_used >= max_attempts:
        return Transition(LeadState.EXHAUSTED)
    if phone_is_dnd:
        return Transition(LeadState.DND_BLOCKED)
    ready_at = ready_at_after(result, rules)
    if result.disposition == rules.settings.callback_disposition:
        return Transition(LeadState.CALLBACK_WAIT, ready_at)
    return Transition(LeadState.RETRY_WAIT, ready_at)


def on_phone_dnd(state: LeadState, has_live_call: bool,
                 attempts_used: int, max_attempts: int) -> LeadState | None:
    """New state for ANOTHER lead on a phone that just became DND, or None for no change.

    A lead with a live call is left alone: when that call ends, on_result applies the
    precedence with phone_is_dnd=True.
    """
    if state in FINAL_STATES or has_live_call:
        return None
    if attempts_used >= max_attempts:
        return LeadState.EXHAUSTED  # precedence: exhausted beats dnd_blocked
    return LeadState.DND_BLOCKED
