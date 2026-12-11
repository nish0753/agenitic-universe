"""Cross-module checks: gates, scheduling and transitions agree over a realistic run.

Each test drives one or two leads through several calls exactly the way the
dispatcher will: ask the gate, "place" a call, apply its result, repeat.
"""
from dataclasses import replace

from solution.domain.gates import Gate, LeadView, first_blocking_gate
from solution.domain.models import CallResult, LeadState
from solution.domain.scheduling import next_dialable_at, priority_key
from solution.domain.transitions import on_phone_dnd, on_result
from solution.tests.conftest import ist


def _view(campaign_id, lead_id, state, ready_at, attempts_used, **live):
    return LeadView(campaign_id, lead_id, state, ready_at, attempts_used,
                    lead_has_live_call=live.get("lead_live", False),
                    phone_is_dnd=live.get("dnd", False),
                    phone_has_live_call=live.get("phone_live", False),
                    tenant_inflight=live.get("tenant", 0))


def test_retry_then_after_hours_callback_then_exhausted(rules):
    cid, lid = "c_acme_renewals", "ren_0001"
    renewals = rules.campaign(cid)

    # Thu 17:30 -- fresh lead, window open: dial attempt 1
    lead = _view(cid, lid, LeadState.PENDING, None, 0)
    assert first_blocking_gate(lead, ist(12, 17, 30), rules) is None

    # attempt 1: no answer, ends 17:31 -> retry at 18:31
    t = on_result(CallResult("no_answer", None, ist(12, 17, 31)), 1, renewals.max_attempts, False, rules)
    assert (t.state, t.ready_at) == (LeadState.RETRY_WAIT, ist(12, 18, 31))
    lead = replace(lead, state=t.state, ready_at=t.ready_at, attempts_used=1)
    assert first_blocking_gate(lead, ist(12, 18, 0), rules) == Gate.NOT_READY
    assert first_blocking_gate(lead, ist(12, 18, 31), rules) is None

    # attempt 2: callback requested for 19:45, after renewals closes at 19:00
    cb = CallResult("completed", "callback_requested", ist(12, 18, 36), callback_at=ist(12, 19, 45))
    t = on_result(cb, 2, renewals.max_attempts, False, rules)
    assert (t.state, t.ready_at) == (LeadState.CALLBACK_WAIT, ist(12, 19, 45))
    lead = replace(lead, state=t.state, ready_at=t.ready_at, attempts_used=2)
    assert first_blocking_gate(lead, ist(12, 19, 45), rules) == Gate.WINDOW
    opening = next_dialable_at(lead.ready_at, ist(12, 19, 45), renewals, rules)
    assert opening == ist(13, 10, 0)  # Fri 10:00

    # at the opening the due callback outranks a fresh lead (R6)
    fresh = _view(cid, "ren_0002", LeadState.PENDING, None, 0)
    queue = sorted([fresh, lead], key=lambda v: priority_key(v.state, v.ready_at, v.campaign_id, v.lead_id))
    assert queue[0].lead_id == lid
    assert first_blocking_gate(lead, opening, rules) is None

    # attempt 3 (final): no answer -> exhausted, never dialled again
    t = on_result(CallResult("no_answer", None, ist(13, 10, 1)), 3, renewals.max_attempts, False, rules)
    assert t.state == LeadState.EXHAUSTED
    lead = replace(lead, state=t.state, ready_at=None, attempts_used=3)
    assert first_blocking_gate(lead, ist(13, 12, 0), rules) == Gate.FINAL


def test_dnd_on_shared_phone_while_other_campaign_call_is_live(rules):
    """The 15 shared acme phones: feedback lead says dnd while the renewals lead's call is live."""
    renewals_lead = _view("c_acme_renewals", "ren_0007", LeadState.RETRY_WAIT, ist(12, 17, 0), 2,
                          lead_live=True, phone_live=True)
    max_attempts = rules.campaign("c_acme_feedback").max_attempts

    # feedback lead answers "dnd": it is COMPLETED, not dnd_blocked
    t = on_result(CallResult("completed", "dnd", ist(12, 17, 45)), 1, max_attempts, False, rules)
    assert t.state == LeadState.COMPLETED

    # fan-out leaves the renewals lead alone while its call is live ...
    assert on_phone_dnd(renewals_lead.state, renewals_lead.lead_has_live_call,
                        renewals_lead.attempts_used, max_attempts) is None

    # ... and when that call ends unanswered, precedence makes it dnd_blocked
    t = on_result(CallResult("no_answer", None, ist(12, 17, 50)), 2, max_attempts, True, rules)
    assert t.state == LeadState.DND_BLOCKED

    # had that been its final attempt, exhausted would win over dnd_blocked
    t = on_result(CallResult("no_answer", None, ist(12, 17, 50)), 3, max_attempts, True, rules)
    assert t.state == LeadState.EXHAUSTED

    # and a pending lead on a DND phone can never pass the gates
    pending = _view("c_acme_renewals", "ren_0008", LeadState.PENDING, None, 0, dnd=True)
    assert first_blocking_gate(pending, ist(12, 18, 0), rules) == Gate.DND
