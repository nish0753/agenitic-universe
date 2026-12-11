from dataclasses import replace

import pytest

from solution.domain.gates import Gate, LeadView, first_blocking_gate
from solution.domain.models import LeadState
from solution.tests.conftest import ist

NOW = ist(12, 17, 30)  # Thu, every fixture window open

CLEAR = LeadView(
    campaign_id="c_acme_renewals", lead_id="ren_0001", state=LeadState.PENDING, ready_at=None,
    attempts_used=0, lead_has_live_call=False, phone_is_dnd=False, phone_has_live_call=False,
    tenant_inflight=0,
)


def _gate(rules, now=NOW, **changes):
    return first_blocking_gate(replace(CLEAR, **changes), now, rules)


def test_clear_lead_may_be_dialled(rules):
    assert _gate(rules) is None


# ----------------------------------------------------------------- each gate on its own
@pytest.mark.parametrize("state", [LeadState.COMPLETED, LeadState.EXHAUSTED, LeadState.DND_BLOCKED])
def test_final_lead_is_never_dialled(rules, state):
    assert _gate(rules, state=state) == Gate.FINAL


def test_retry_not_due_yet(rules):
    assert _gate(rules, state=LeadState.RETRY_WAIT, ready_at=ist(12, 17, 31)) == Gate.NOT_READY


def test_ready_at_is_inclusive(rules):
    assert _gate(rules, state=LeadState.RETRY_WAIT, ready_at=NOW) is None


def test_outside_window(rules):
    assert _gate(rules, now=ist(12, 19, 0)) == Gate.WINDOW          # renewals closed
    assert _gate(rules, now=ist(12, 18, 59, 30)) == Gate.WINDOW     # inside the cutoff


def test_due_callback_still_waits_for_the_window(rules):
    view = dict(state=LeadState.CALLBACK_WAIT, ready_at=ist(12, 19, 30))
    assert _gate(rules, now=ist(12, 20, 0), **view) == Gate.WINDOW
    assert _gate(rules, now=ist(13, 10, 0), **view) is None


def test_attempts_exhausted(rules):
    assert _gate(rules, attempts_used=2) is None
    assert _gate(rules, attempts_used=3) == Gate.ATTEMPTS


def test_lead_with_live_call(rules):
    assert _gate(rules, lead_has_live_call=True, phone_has_live_call=True) == Gate.LEAD_LIVE


def test_dnd_phone(rules):
    assert _gate(rules, phone_is_dnd=True) == Gate.DND


def test_phone_busy_in_another_campaign(rules):
    assert _gate(rules, phone_has_live_call=True) == Gate.PHONE_LIVE


# ----------------------------------------------------------------- R2 per-tenant limits from config
def test_acme_limit_is_four(rules):
    assert _gate(rules, tenant_inflight=3) is None
    assert _gate(rules, tenant_inflight=4) == Gate.TENANT


def test_zen_limit_is_three(rules):
    zen = dict(campaign_id="c_zen_winback", lead_id="zen_0001")
    assert _gate(rules, tenant_inflight=2, **zen) is None
    assert _gate(rules, tenant_inflight=3, **zen) == Gate.TENANT


# ----------------------------------------------------------------- order
def test_first_failing_gate_is_reported(rules):
    everything_wrong = dict(
        state=LeadState.RETRY_WAIT, ready_at=ist(12, 18, 0), attempts_used=3,
        lead_has_live_call=True, phone_is_dnd=True, phone_has_live_call=True, tenant_inflight=4,
    )
    assert _gate(rules, **everything_wrong) == Gate.NOT_READY
    assert _gate(rules, **dict(everything_wrong, ready_at=None)) == Gate.ATTEMPTS
    assert _gate(rules, **dict(everything_wrong, ready_at=None, attempts_used=0)) == Gate.LEAD_LIVE
    assert _gate(rules, phone_is_dnd=True, phone_has_live_call=True, tenant_inflight=4) == Gate.DND
    assert _gate(rules, phone_has_live_call=True, tenant_inflight=4) == Gate.PHONE_LIVE


def test_window_reported_before_live_state(rules):
    assert _gate(rules, now=ist(12, 21, 0), tenant_inflight=4, phone_has_live_call=True) == Gate.WINDOW
