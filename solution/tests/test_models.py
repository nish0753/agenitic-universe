from datetime import time

import pytest

from solution.domain.models import (
    COUNTED_STATUSES,
    FINAL_STATES,
    LIVE_STATUSES,
    AttemptStatus,
    Campaign,
    LeadState,
    RetryPolicy,
    Settings,
    Tenant,
    Window,
)


def test_live_statuses_hold_a_slot_and_ended_does_not():
    assert LIVE_STATUSES == {"dialing", "unknown", "active"}
    assert AttemptStatus.ENDED not in LIVE_STATUSES


def test_not_placed_never_counts_as_an_attempt():
    assert COUNTED_STATUSES == {"dialing", "unknown", "active", "ended"}
    assert AttemptStatus.NOT_PLACED not in COUNTED_STATUSES


def test_final_states_are_the_three_csv_values():
    assert FINAL_STATES == {"completed", "exhausted", "dnd_blocked"}
    assert LeadState.CALLBACK_WAIT not in FINAL_STATES


def test_default_terminal_dispositions_match_r7():
    assert Settings().terminal_dispositions == {"interested", "not_interested", "wrong_number", "dnd"}
    assert Settings().callback_disposition not in Settings().terminal_dispositions


def test_window_rejects_inverted_hours_and_bad_days():
    with pytest.raises(ValueError):
        Window(time(19, 0), time(10, 0))
    with pytest.raises(ValueError):
        Window(time(10, 0), time(19, 0), frozenset({"monday"}))


def test_limits_must_be_positive():
    with pytest.raises(ValueError):
        Tenant("t", 0)
    with pytest.raises(ValueError):
        Campaign("c", "t", Window(time(10, 0), time(19, 0)), 0)


def test_retry_policy_lookup():
    rp = RetryPolicy({"no_answer": 60, "busy": 60, "failed": 15})
    assert rp.minutes_after("failed") == 15
    assert rp.minutes_after("completed") is None
