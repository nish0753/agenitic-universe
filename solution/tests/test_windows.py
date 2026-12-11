from datetime import time, timedelta, timezone

from solution.domain.models import Window
from solution.domain.windows import can_start, effective_open
from solution.tests.conftest import ALL_DAYS, ist, make_rules


def _c(rules, cid):
    return rules.campaign(cid)


# ----------------------------------------------------------------- can_start (R1)
def test_open_at_sim_start(rules):
    # Thu 12 Nov 17:30 IST: renewals (10-19), feedback (11-20:30), zen (09:30-18) all open
    for cid in ("c_acme_renewals", "c_acme_feedback", "c_zen_winback"):
        assert can_start(ist(12, 17, 30), _c(rules, cid), rules)


def test_window_start_is_inclusive(rules):
    assert can_start(ist(13, 10, 0), _c(rules, "c_acme_renewals"), rules)
    assert not can_start(ist(13, 9, 59, 59), _c(rules, "c_acme_renewals"), rules)


def test_start_cutoff_before_close(rules):
    renewals = _c(rules, "c_acme_renewals")  # closes 19:00, cutoff 60 s
    assert can_start(ist(12, 18, 58, 59), renewals, rules)
    assert not can_start(ist(12, 18, 59, 0), renewals, rules)
    assert not can_start(ist(12, 19, 0), renewals, rules)


def test_days_are_respected(rules):
    sun = ist(15, 12, 0)  # Sunday 15 Nov
    assert not can_start(sun, _c(rules, "c_acme_renewals"), rules)  # Mon-Sat
    assert can_start(sun, _c(rules, "c_acme_feedback"), rules)      # daily
    assert not can_start(ist(14, 12, 0), _c(rules, "c_zen_winback"), rules)  # Sat, Mon-Fri only


def test_instant_in_another_timezone_is_judged_in_ist(rules):
    utc_noon = ist(12, 17, 30).astimezone(timezone.utc)  # 12:00Z == 17:30 IST
    assert can_start(utc_noon, _c(rules, "c_zen_winback"), rules)
    assert not can_start(utc_noon + timedelta(minutes=30), _c(rules, "c_zen_winback"), rules)


# ----------------------------------------------------------------- effective_open
def test_returns_t_itself_when_already_open(rules):
    t = ist(12, 17, 30)
    assert effective_open(t, _c(rules, "c_acme_renewals"), rules) == t


def test_before_open_same_day(rules):
    assert effective_open(ist(13, 8, 0), _c(rules, "c_acme_renewals"), rules) == ist(13, 10, 0)


def test_after_close_rolls_to_next_day(rules):
    # feedback is daily 11:00-20:30; 20:29:30 is inside the 60 s cutoff
    assert effective_open(ist(12, 20, 29, 30), _c(rules, "c_acme_feedback"), rules) == ist(13, 11, 0)


def test_zen_weekend_rollover(rules):
    # Fri 13 Nov 18:00 -> Mon 16 Nov 09:30 (Sat and Sun not allowed)
    assert effective_open(ist(13, 18, 0), _c(rules, "c_zen_winback"), rules) == ist(16, 9, 30)


def test_renewals_skips_sunday(rules):
    # Sat 14 Nov 19:00 -> Mon 16 Nov 10:00
    assert effective_open(ist(14, 19, 0), _c(rules, "c_acme_renewals"), rules) == ist(16, 10, 0)


def test_overnight_wait(rules):
    # Thu 21:00: nothing open; renewals next at Fri 10:00
    assert effective_open(ist(12, 21, 0), _c(rules, "c_acme_renewals"), rules) == ist(13, 10, 0)


# ----------------------------------------------------------------- regulatory window binds
def test_regulatory_window_clips_a_wide_campaign():
    rules = make_rules(c_wide=Window(time(8, 0), time(22, 0), ALL_DAYS))
    wide = rules.campaign("c_wide")
    assert not can_start(ist(13, 8, 30), wide, rules)        # campaign open, regulation not
    assert effective_open(ist(13, 8, 30), wide, rules) == ist(13, 9, 0)
    assert can_start(ist(13, 20, 58, 59), wide, rules)
    assert not can_start(ist(13, 20, 59, 0), wide, rules)    # 21:00 regulatory close - cutoff
    assert not can_start(ist(13, 21, 30), wide, rules)       # campaign open until 22:00
    assert effective_open(ist(13, 21, 30), wide, rules) == ist(14, 9, 0)


def test_campaign_entirely_outside_regulation_never_opens():
    rules = make_rules(c_night=Window(time(21, 30), time(23, 0), ALL_DAYS))
    night = rules.campaign("c_night")
    assert not can_start(ist(13, 22, 0), night, rules)
    assert effective_open(ist(13, 22, 0), night, rules) is None


def test_no_allowed_days_never_opens():
    rules = make_rules(c_never=Window(time(10, 0), time(19, 0), frozenset()))
    assert effective_open(ist(12, 17, 30), rules.campaign("c_never"), rules) is None


def test_window_shorter_than_cutoff_never_opens():
    rules = make_rules(c_tiny=Window(time(10, 0), time(10, 0, 30), ALL_DAYS))
    assert effective_open(ist(12, 9, 0), rules.campaign("c_tiny"), rules) is None
