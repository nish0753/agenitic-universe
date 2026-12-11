from datetime import timedelta

import pytest

from solution.domain.models import CallResult, LeadState
from solution.domain.transitions import UNRECOGNISED_RESULT, Transition, on_phone_dnd, on_result
from solution.tests.conftest import ist

ENDED = ist(12, 17, 40)
CB = ist(12, 19, 0)
MAX = 3


def _r(status, disposition=None, callback_at=None):
    return CallResult(status=status, disposition=disposition, ended_at=ENDED, callback_at=callback_at)


def _apply(rules, result, attempts_used=1, phone_is_dnd=False):
    return on_result(result, attempts_used, MAX, phone_is_dnd, rules)


# ----------------------------------------------------------------- R7 terminal
@pytest.mark.parametrize("disposition", ["interested", "not_interested", "wrong_number", "dnd"])
def test_terminal_disposition_completes_the_lead(rules, disposition):
    assert _apply(rules, _r("completed", disposition)) == Transition(LeadState.COMPLETED)


def test_terminal_beats_exhausted_and_dnd(rules):
    # final attempt, phone already DND elsewhere: completed still wins (R9 precedence)
    t = _apply(rules, _r("completed", "interested"), attempts_used=MAX, phone_is_dnd=True)
    assert t.state == LeadState.COMPLETED


def test_lead_that_answered_dnd_is_completed_not_dnd_blocked(rules):
    assert _apply(rules, _r("completed", "dnd"), phone_is_dnd=True).state == LeadState.COMPLETED


# ----------------------------------------------------------------- R4/R9 exhausted
def test_callback_on_final_attempt_is_exhausted(rules):
    assert _apply(rules, _r("completed", "callback_requested", CB), attempts_used=MAX).state \
        == LeadState.EXHAUSTED


@pytest.mark.parametrize("status", ["no_answer", "busy", "failed"])
def test_unanswered_final_attempt_is_exhausted(rules, status):
    assert _apply(rules, _r(status), attempts_used=MAX).state == LeadState.EXHAUSTED


def test_exhausted_beats_dnd_blocked(rules):
    assert _apply(rules, _r("no_answer"), attempts_used=MAX, phone_is_dnd=True).state \
        == LeadState.EXHAUSTED


# ----------------------------------------------------------------- R8 dnd_blocked
def test_non_final_lead_on_dnd_phone_is_blocked(rules):
    assert _apply(rules, _r("no_answer"), phone_is_dnd=True) == Transition(LeadState.DND_BLOCKED)
    assert _apply(rules, _r("completed", "callback_requested", CB), phone_is_dnd=True).state \
        == LeadState.DND_BLOCKED


# ----------------------------------------------------------------- R5/R6 waits
def test_callback_waits_until_callback_at(rules):
    assert _apply(rules, _r("completed", "callback_requested", CB)) \
        == Transition(LeadState.CALLBACK_WAIT, CB)


@pytest.mark.parametrize("status, minutes", [("no_answer", 60), ("busy", 60), ("failed", 15)])
def test_unanswered_call_waits_to_retry(rules, status, minutes):
    assert _apply(rules, _r(status), attempts_used=2) \
        == Transition(LeadState.RETRY_WAIT, ENDED + timedelta(minutes=minutes))


# ----------------------------------------------------------------- dead-code guard
@pytest.mark.parametrize("result", [
    _r("completed", "voicemail"),             # disposition outside the vocabulary
    _r("completed", None),                    # completed with no disposition
    _r("cancelled"),                          # unknown status
    _r("completed", "callback_requested"),    # callback without callback_at
    _r("no_answer", "interested_maybe"),      # unanswered status carrying a disposition
])
def test_unrecognised_result_completes_with_anomaly_and_never_raises(rules, result):
    t = _apply(rules, result, attempts_used=1)
    assert t == Transition(LeadState.COMPLETED, None, UNRECOGNISED_RESULT)


def test_recognised_results_carry_no_anomaly(rules):
    for r in (_r("completed", "interested"), _r("completed", "callback_requested", CB), _r("busy")):
        assert _apply(rules, r).anomaly is None


# ----------------------------------------------------------------- DND fan-out (R8)
def test_fanout_blocks_idle_non_final_leads():
    for state in (LeadState.PENDING, LeadState.RETRY_WAIT, LeadState.CALLBACK_WAIT):
        assert on_phone_dnd(state, has_live_call=False, attempts_used=1, max_attempts=MAX) \
            == LeadState.DND_BLOCKED


def test_fanout_leaves_a_lead_with_a_live_call_for_on_result():
    assert on_phone_dnd(LeadState.RETRY_WAIT, has_live_call=True, attempts_used=2, max_attempts=MAX) is None


@pytest.mark.parametrize("state", [LeadState.COMPLETED, LeadState.EXHAUSTED, LeadState.DND_BLOCKED])
def test_fanout_never_changes_a_final_lead(state):
    assert on_phone_dnd(state, has_live_call=False, attempts_used=MAX, max_attempts=MAX) is None


def test_fanout_respects_exhausted_precedence():
    assert on_phone_dnd(LeadState.RETRY_WAIT, has_live_call=False, attempts_used=MAX, max_attempts=MAX) \
        == LeadState.EXHAUSTED
