import sqlite3
from collections import Counter

import pytest

from solution.config import LeadRow, fixtures_hash, load_leads
from solution.store.db import connect, meta_get
from solution.store.loader import FIXTURES_HASH_KEY, FixturesChanged, load_fixtures

LEADS = load_leads()
HASH = fixtures_hash()


@pytest.fixture
def path(tmp_path):
    return tmp_path / "data" / "dispatcher.sqlite"


def _count(conn):
    return conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0]


def test_first_load_inserts_all_200_as_pending(path):
    conn = connect(path)
    assert load_fixtures(conn, LEADS, HASH) == 200
    rows = conn.execute("SELECT campaign_id, state, ready_at_sim FROM leads").fetchall()
    assert Counter(r["campaign_id"] for r in rows) == {
        "c_acme_renewals": 70, "c_acme_feedback": 60, "c_zen_winback": 70}
    assert {r["state"] for r in rows} == {"pending"}
    assert {r["ready_at_sim"] for r in rows} == {None}
    assert meta_get(conn, FIXTURES_HASH_KEY) == HASH


def test_reload_after_restart_inserts_nothing(path):
    load_fixtures(connect(path), LEADS, HASH)
    conn = connect(path)  # simulated restart
    assert load_fixtures(conn, LEADS, HASH) == 0
    assert _count(conn) == 200


def test_reload_never_resets_progress(path):
    conn = connect(path)
    load_fixtures(conn, LEADS, HASH)
    conn.execute("UPDATE leads SET state = 'retry_wait', ready_at_sim = '2026-11-12T18:31:00.000000+05:30'"
                 " WHERE lead_id = 'ren_0001'")
    load_fixtures(conn, LEADS, HASH)
    row = conn.execute("SELECT state, ready_at_sim FROM leads WHERE lead_id = 'ren_0001'").fetchone()
    assert tuple(row) == ("retry_wait", "2026-11-12T18:31:00.000000+05:30")


def test_changed_fixtures_are_refused_and_nothing_is_touched(path):
    conn = connect(path)
    load_fixtures(conn, LEADS, HASH)
    edited = LEADS[:-1] + [LeadRow("c_zen_winback", "zen_9999", "+919999999999")]
    with pytest.raises(FixturesChanged, match="--reset"):
        load_fixtures(conn, edited, "a-different-hash")
    assert _count(conn) == 200
    assert meta_get(conn, FIXTURES_HASH_KEY) == HASH
    assert not conn.in_transaction


def test_load_that_fails_mid_transaction_leaves_nothing(path):
    """Row 101 violates NOT NULL inside the transaction, after 100 inserts succeeded."""
    conn = connect(path)
    poisoned = LEADS[:100] + [LeadRow("c_zen_winback", None, "+919999999999")] + LEADS[100:]
    with pytest.raises(sqlite3.IntegrityError, match="NOT NULL"):
        load_fixtures(conn, poisoned, HASH)
    assert not conn.in_transaction
    assert _count(conn) == 0
    assert meta_get(conn, FIXTURES_HASH_KEY) is None
    assert load_fixtures(conn, LEADS, HASH) == 200  # and a clean retry works


def test_lead_count_mismatch_under_same_hash_is_refused(path):
    conn = connect(path)
    load_fixtures(conn, LEADS, HASH)
    conn.execute("DELETE FROM leads WHERE lead_id = 'ren_0001'")
    load_fixtures(conn, LEADS, HASH)  # re-inserts the missing one: count is 200 again
    assert _count(conn) == 200
    with pytest.raises(FixturesChanged):
        load_fixtures(conn, LEADS[:-1], HASH)  # same hash but a lead missing from input
