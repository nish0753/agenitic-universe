from dataclasses import replace
from datetime import timedelta

import pytest

from solution.domain.models import CallResult, LeadState, RetryPolicy
from solution.domain.scheduling import next_dialable_at, priority_key, ready_at_after
from solution.tests.conftest import ist

ENDED = ist(12, 17, 40)


def _result(status, disposition=None, callback_at=None):
    return CallResult(status=status, disposition=disposition, ended_at=ENDED, callback_at=callback_at)


# ----------------------------------------------------------------- R5 retry waits
@pytest.mark.parametrize("status, minutes", [("no_answer", 60), ("busy", 60), ("failed", 15)])
def test_retry_wait_measured_from_provider_ended_at(rules, status, minutes):
    assert ready_at_after(_result(status), rules) == ENDED + timedelta(minutes=minutes)


def test_retry_waits_come_from_config(rules):
    slower = replace(rules, retry=RetryPolicy({"no_answer": 90, "busy": 60, "failed": 30}))
    assert ready_at_after(_result("failed"), slower) == ENDED + timedelta(minutes=30)


# ----------------------------------------------------------------- R6 callbacks
def test_callback_ready_at_is_callback_at(rules):
    cb = ist(12, 18, 10)  # earlier than ended_at + 60 min: the callback time wins
    assert ready_at_after(_result("completed", "callback_requested", cb), rules) == cb


def test_callback_without_time_is_rejected(rules):
    with pytest.raises(ValueError):
        ready_at_after(_result("completed", "callback_requested"), rules)


@pytest.mark.parametrize("disposition", ["interested", "not_interested", "wrong_number", "dnd"])
def test_terminal_result_sets_no_wait(rules, disposition):
    assert ready_at_after(_result("completed", disposition), rules) is None


# ----------------------------------------------------------------- priority (R6)
def test_callbacks_before_retries_before_fresh():
    leads = [
        (LeadState.PENDING, None, "c_acme_feedback", "fb_0001"),
        (LeadState.RETRY_WAIT, ist(12, 17, 0), "c_acme_feedback", "fb_0002"),
        (LeadState.CALLBACK_WAIT, ist(12, 17, 20), "c_zen_winback", "zen_0009"),
    ]
    ordered = sorted(leads, key=lambda l: priority_key(*l))
    assert [l[0] for l in ordered] == [LeadState.CALLBACK_WAIT, LeadState.RETRY_WAIT, LeadState.PENDING]


def test_within_a_class_oldest_due_first_then_ids():
    leads = [
        (LeadState.RETRY_WAIT, ist(12, 17, 20), "c_acme_renewals", "ren_0001"),
        (LeadState.RETRY_WAIT, ist(12, 17, 5), "c_zen_winback", "zen_0002"),
        (LeadState.RETRY_WAIT, ist(12, 17, 5), "c_acme_feedback", "fb_0003"),
    ]
    ordered = sorted(leads, key=lambda l: priority_key(*l))
    assert [l[3] for l in ordered] == ["fb_0003", "zen_0002", "ren_0001"]


def test_fresh_leads_ordered_by_campaign_then_lead():
    leads = [
        (LeadState.PENDING, None, "c_zen_winback", "zen_0001"),
        (LeadState.PENDING, None, "c_acme_renewals", "ren_0002"),
        (LeadState.PENDING, None, "c_acme_renewals", "ren_0001"),
    ]
    ordered = sorted(leads, key=lambda l: priority_key(*l))
    assert [l[3] for l in ordered] == ["ren_0001", "ren_0002", "zen_0001"]


@pytest.mark.parametrize("state", [LeadState.COMPLETED, LeadState.EXHAUSTED, LeadState.DND_BLOCKED])
def test_final_leads_have_no_priority(state):
    with pytest.raises(ValueError):
        priority_key(state, None, "c", "l")


# ----------------------------------------------------------------- next_dialable_at
def test_fresh_lead_in_open_window_is_dialable_now(rules):
    now = ist(12, 17, 30)
    assert next_dialable_at(None, now, rules.campaign("c_acme_renewals"), rules) == now


def test_past_ready_at_means_now(rules):
    now = ist(12, 17, 30)
    assert next_dialable_at(ist(12, 17, 0), now, rules.campaign("c_acme_renewals"), rules) == now


def test_future_ready_at_inside_window(rules):
    ready = ist(12, 18, 30)
    assert next_dialable_at(ready, ist(12, 17, 30), rules.campaign("c_acme_renewals"), rules) == ready


def test_callback_after_close_moves_to_next_opening(rules):
    # renewals closes 19:00 Thu; a 19:30 callback is dialable Fri 10:00
    got = next_dialable_at(ist(12, 19, 30), ist(12, 17, 30), rules.campaign("c_acme_renewals"), rules)
    assert got == ist(13, 10, 0)
