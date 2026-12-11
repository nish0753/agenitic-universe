"""Candidate pre-filter and attempt numbering, against real rows."""
import random
from datetime import timedelta

import pytest

from solution.config import fixtures_hash, load_leads, load_rules
from solution.domain.models import LeadState
from solution.domain.scheduling import priority_key
from solution.store.db import connect
from solution.store.loader import load_fixtures
from solution.store.queries import (
    claimable_leads, next_attempt_no, tenant_inflight_counts,
)
from solution.store.times import from_db, to_db
from solution.tests.conftest import ist

LEADS = load_leads()
RULES = load_rules()
ALL_CAMPAIGNS = tuple(RULES.campaigns)
ALL_TENANTS = tuple(RULES.tenants)
NOW = ist(12, 17, 30)


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "d.sqlite")
    load_fixtures(c, LEADS, fixtures_hash())
    yield c
    c.close()


def _set(conn, lead_id, state, ready_at=None):
    conn.execute("UPDATE leads SET state = ?, ready_at_sim = ? WHERE lead_id = ?",
                 (state, to_db(ready_at), lead_id))


def _claimable(conn, now=NOW, campaigns=ALL_CAMPAIGNS, tenants=ALL_TENANTS):
    return claimable_leads(conn, now, campaigns, tenants, RULES)


def _attempt(conn, lead_id, attempt_no, status):
    lead = next(l for l in LEADS if l.lead_id == lead_id)
    conn.execute(
        "INSERT INTO attempts (request_id, campaign_id, lead_id, attempt_no, tenant_id, phone,"
        " status, dialed_at_sim) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (f"{lead.campaign_id}:{lead_id}:{attempt_no}", lead.campaign_id, lead_id, attempt_no,
         RULES.tenant_of(lead.campaign_id).tenant_id, lead.phone, status, to_db(NOW)))


# ----------------------------------------------------------------- order == priority_key
def test_sql_order_matches_priority_key_on_shuffled_data(conn):
    rng = random.Random(7)
    states = list(LeadState)
    for lead in LEADS:
        state = rng.choice(states)
        ready = None if state == LeadState.PENDING else NOW - timedelta(minutes=rng.randint(0, 600))
        if rng.random() < 0.15:  # several leads due at the exact same instant: tie-breaks matter
            ready = None if state == LeadState.PENDING else NOW - timedelta(minutes=30)
        _set(conn, lead.lead_id, state, ready)

    rows = conn.execute("SELECT campaign_id, lead_id, state, ready_at_sim FROM leads").fetchall()
    expected = sorted(
        ((r["campaign_id"], r["lead_id"]) for r in rows if r["state"] in
         (LeadState.PENDING, LeadState.RETRY_WAIT, LeadState.CALLBACK_WAIT)),
        key=lambda k: priority_key(*next(
            (LeadState(r["state"]), from_db(r["ready_at_sim"]), r["campaign_id"], r["lead_id"])
            for r in rows if (r["campaign_id"], r["lead_id"]) == k)),
    )
    assert _claimable(conn) == expected
    assert len(expected) > 50  # the shuffle produced a meaningful mix


# ----------------------------------------------------------------- filters
def test_final_states_are_excluded(conn):
    for i, state in enumerate(("completed", "exhausted", "dnd_blocked")):
        _set(conn, LEADS[i].lead_id, state)
    got = {lid for _, lid in _claimable(conn)}
    assert not got & {LEADS[0].lead_id, LEADS[1].lead_id, LEADS[2].lead_id}
    assert len(got) == 197


def test_ready_at_boundary_is_inclusive_and_future_is_excluded(conn):
    _set(conn, "ren_0001", "retry_wait", NOW)                          # due exactly now
    _set(conn, "ren_0002", "retry_wait", NOW + timedelta(microseconds=1))
    got = {lid for _, lid in _claimable(conn)}
    assert "ren_0001" in got and "ren_0002" not in got


def test_closed_campaign_is_excluded(conn):
    got = _claimable(conn, campaigns=("c_acme_feedback", "c_zen_winback"))
    assert {cid for cid, _ in got} == {"c_acme_feedback", "c_zen_winback"}


def test_full_tenant_does_not_starve_the_other(conn):
    """acme leads would sort first (c_acme_* < c_zen_*); with acme full, zen still comes back."""
    got = _claimable(conn, tenants=("zen_retail",))
    assert got and {cid for cid, _ in got} == {"c_zen_winback"}
    assert len(got) == 70


def test_nothing_open_or_no_room_returns_nothing(conn):
    assert _claimable(conn, campaigns=()) == []
    assert _claimable(conn, tenants=()) == []


def test_tenant_inflight_counts(conn):
    _attempt(conn, "ren_0001", 1, "dialing")
    _attempt(conn, "fb_0010", 1, "active")
    _attempt(conn, "zen_0001", 1, "unknown")
    _attempt(conn, "zen_0002", 1, "ended")
    _attempt(conn, "zen_0003", 1, "not_placed")
    assert tenant_inflight_counts(conn) == {"acme_insurance": 2, "zen_retail": 1}


# ----------------------------------------------------------------- numbering
def test_first_attempt_is_one(conn):
    assert next_attempt_no(conn, "c_acme_renewals", "ren_0001") == 1


def test_after_ended_attempts_the_next_number(conn):
    _attempt(conn, "ren_0001", 1, "ended")
    assert next_attempt_no(conn, "c_acme_renewals", "ren_0001") == 2
    _attempt(conn, "ren_0001", 2, "ended")
    assert next_attempt_no(conn, "c_acme_renewals", "ren_0001") == 3


def test_not_placed_number_is_rearmed_not_skipped(conn):
    _attempt(conn, "ren_0001", 1, "ended")
    _attempt(conn, "ren_0001", 2, "not_placed")
    assert next_attempt_no(conn, "c_acme_renewals", "ren_0001") == 2


def test_tie_break_is_campaign_before_lead(conn):
    """Fixture ids can't tell the two apart (fb_<ren_<zen_ matches campaign order), so craft
    ids where they disagree: same priority, same ready_at, lead order opposite to campaign."""
    conn.execute("UPDATE leads SET state = 'completed'")
    conn.execute("INSERT INTO leads (campaign_id, lead_id, phone) VALUES "
                 "('c_zen_winback', 'a_first_by_lead', '+919100000001'), "
                 "('c_acme_renewals', 'z_last_by_lead', '+919100000002')")
    assert _claimable(conn) == [("c_acme_renewals", "z_last_by_lead"),
                                ("c_zen_winback", "a_first_by_lead")]
