"""Read queries against real rows: counts, gate snapshots, journal."""
import json
import sqlite3

import pytest

from solution.config import fixtures_hash, load_leads, load_rules
from solution.domain.gates import Gate, first_blocking_gate
from solution.domain.models import LeadState
from solution.store.db import JOURNAL_KINDS, connect, transaction
from solution.store.loader import load_fixtures
from solution.store.queries import (
    COUNTED_SQL, LIVE_SQL, accepted_attempts, append_journal, attempts_used, build_lead_view,
    journal_counts,
)
from solution.store.times import to_db
from solution.tests.conftest import ist

LEADS = load_leads()
RULES = load_rules()
NOW = ist(12, 17, 30)

# One of the 15 phones shared by the two acme campaigns.
_by = lambda cid: {l.phone: l for l in LEADS if l.campaign_id == cid}
SHARED = sorted(_by("c_acme_renewals").keys() & _by("c_acme_feedback").keys())[0]
REN = _by("c_acme_renewals")[SHARED]
FB = _by("c_acme_feedback")[SHARED]


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "d.sqlite")
    load_fixtures(c, LEADS, fixtures_hash())
    yield c
    c.close()


def _attempt(conn, lead, attempt_no, status, tenant="acme_insurance"):
    conn.execute(
        "INSERT INTO attempts (request_id, campaign_id, lead_id, attempt_no, tenant_id, phone,"
        " status, dialed_at_sim) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (f"{lead.campaign_id}:{lead.lead_id}:{attempt_no}", lead.campaign_id, lead.lead_id,
         attempt_no, tenant, lead.phone, status, to_db(NOW)))


def _gate(conn, lead):
    return first_blocking_gate(build_lead_view(conn, lead.campaign_id, lead.lead_id, RULES), NOW, RULES)


def test_sql_status_sets_come_from_the_domain():
    assert LIVE_SQL == "('active','dialing','unknown')"
    assert COUNTED_SQL == "('active','dialing','ended','unknown')"


# ----------------------------------------------------------------- the two counts
def test_ended_plus_unknown_is_two_used_but_one_accepted(conn):
    _attempt(conn, REN, 1, "ended")
    _attempt(conn, REN, 2, "unknown")
    assert attempts_used(conn, REN.campaign_id, REN.lead_id) == 2
    assert accepted_attempts(conn, REN.campaign_id, REN.lead_id) == 1


def test_not_placed_counts_for_neither(conn):
    _attempt(conn, REN, 1, "not_placed")
    assert attempts_used(conn, REN.campaign_id, REN.lead_id) == 0
    assert accepted_attempts(conn, REN.campaign_id, REN.lead_id) == 0


def test_counts_are_per_lead(conn):
    _attempt(conn, REN, 1, "ended")
    assert attempts_used(conn, FB.campaign_id, FB.lead_id) == 0


# ----------------------------------------------------------------- snapshots through the real gate
def test_fresh_lead_is_dialable(conn):
    view = build_lead_view(conn, REN.campaign_id, REN.lead_id, RULES)
    assert (view.state, view.ready_at, view.attempts_used, view.tenant_inflight) == (
        LeadState.PENDING, None, 0, 0)
    assert _gate(conn, REN) is None


def test_live_call_on_shared_phone_blocks_the_other_campaign(conn):
    _attempt(conn, REN, 1, "active")
    assert _gate(conn, REN) == Gate.LEAD_LIVE
    assert _gate(conn, FB) == Gate.PHONE_LIVE


def test_dnd_phone_blocks(conn):
    conn.execute("INSERT INTO dnd_phones VALUES (?, ?, 'provider_rejection')", (SHARED, to_db(NOW)))
    assert _gate(conn, FB) == Gate.DND


def test_tenant_count_spans_campaigns_and_ignores_other_tenants(conn):
    unshared = lambda cid: [l for l in LEADS if l.campaign_id == cid
                            and l.phone not in _by("c_acme_renewals").keys() & _by("c_acme_feedback").keys()]
    two_renewals = [l for l in unshared("c_acme_renewals") if l.lead_id != REN.lead_id][:2]
    two_feedback = unshared("c_acme_feedback")[:2]
    for lead in two_renewals + two_feedback:  # 4 live calls across BOTH acme campaigns
        _attempt(conn, lead, 1, "dialing")
    zen = next(l for l in LEADS if l.campaign_id == "c_zen_winback")
    _attempt(conn, zen, 1, "active", tenant="zen_retail")
    assert build_lead_view(conn, REN.campaign_id, REN.lead_id, RULES).tenant_inflight == 4
    assert _gate(conn, REN) == Gate.TENANT
    other_zen = [l for l in LEADS if l.campaign_id == "c_zen_winback"][1]
    assert build_lead_view(conn, other_zen.campaign_id, other_zen.lead_id, RULES).tenant_inflight == 1


def test_ready_at_is_read_back_as_an_aware_instant(conn):
    conn.execute("UPDATE leads SET state = 'retry_wait', ready_at_sim = ? WHERE lead_id = ?",
                 (to_db(ist(12, 18, 31)), REN.lead_id))
    view = build_lead_view(conn, REN.campaign_id, REN.lead_id, RULES)
    assert view.ready_at == ist(12, 18, 31)
    assert _gate(conn, REN) == Gate.NOT_READY


def test_unknown_lead_raises(conn):
    with pytest.raises(LookupError):
        build_lead_view(conn, "c_acme_renewals", "ren_9999", RULES)


# ----------------------------------------------------------------- journal
def test_journal_counts_zero_filled_and_survive_restart(tmp_path):
    path = tmp_path / "j.sqlite"
    c = connect(path)
    assert journal_counts(c) == dict.fromkeys(JOURNAL_KINDS, 0)
    with transaction(c):
        append_journal(c, NOW, "rejection", request_id="c:l:1", campaign_id="c", lead_id="l",
                       detail={"error": "retry_too_early", "detail": "earliest=..."})
        append_journal(c, NOW, "webhook_duplicate", request_id="c:l:1")
        append_journal(c, NOW, "webhook_duplicate", request_id="c:l:1")
    c.close()
    counts = journal_counts(connect(path))  # simulated kill -9 + restart
    assert counts["rejection"] == 1 and counts["webhook_duplicate"] == 2
    assert sum(counts.values()) == 3


def test_journal_row_rolls_back_with_its_state_change(conn):
    with pytest.raises(RuntimeError):
        with transaction(conn):
            conn.execute("UPDATE leads SET state = 'completed' WHERE lead_id = ?", (REN.lead_id,))
            append_journal(conn, NOW, "unrecognised_result", detail={"disposition": "voicemail"})
            raise RuntimeError("crash before COMMIT")
    assert journal_counts(conn)["unrecognised_result"] == 0
    assert build_lead_view(conn, REN.campaign_id, REN.lead_id, RULES).state == LeadState.PENDING


def test_journal_detail_is_json(conn):
    append_journal(conn, NOW, "recovery_pass", detail={"dialing": 1, "unknown": 2})
    row = conn.execute("SELECT at_sim, detail FROM journal").fetchone()
    assert row["at_sim"] == to_db(NOW)
    assert json.loads(row["detail"]) == {"dialing": 1, "unknown": 2}


def test_unknown_journal_kind_is_refused(conn):
    with pytest.raises(sqlite3.IntegrityError):
        append_journal(conn, NOW, "oops")
