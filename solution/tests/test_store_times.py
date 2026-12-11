import sqlite3
from datetime import datetime, timezone

import pytest

from solution.store.times import from_db, to_db
from solution.tests.conftest import ist

T = ist(12, 18, 31)  # zero microseconds: the dangerous case


def test_fixed_format_always_has_microseconds():
    assert to_db(T) == "2026-11-12T18:31:00.000000+05:30"
    assert to_db(T.replace(microsecond=5)) == "2026-11-12T18:31:00.000005+05:30"


def test_any_offset_is_stored_as_ist():
    assert to_db(T.astimezone(timezone.utc)) == "2026-11-12T18:31:00.000000+05:30"


def test_round_trip_preserves_the_instant():
    for t in (T, T.replace(microsecond=123456), T.astimezone(timezone.utc)):
        assert from_db(to_db(t)) == t


def test_none_passes_through():
    assert to_db(None) is None and from_db(None) is None


def test_naive_datetime_is_refused():
    with pytest.raises(ValueError):
        to_db(datetime(2026, 11, 12, 18, 31))


# ----------------------------------------------------------------- against real SQLite
@pytest.fixture
def db():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE leads (lead_id TEXT, ready_at_sim TEXT)")
    conn.execute("INSERT INTO leads VALUES ('ren_0001', ?)", (to_db(T),))
    yield conn
    conn.close()


def _due(conn, now_param):
    return conn.execute("SELECT lead_id FROM leads WHERE ready_at_sim <= ?", (now_param,)).fetchall()


def test_lead_due_exactly_now_is_selected_when_the_parameter_uses_to_db(db):
    assert _due(db, to_db(T)) == [("ren_0001",)]


def test_bare_isoformat_parameter_misses_the_exact_match(db):
    """The bug to_db exists to prevent: same instant, shorter spelling, no match."""
    assert T.isoformat() == "2026-11-12T18:31:00+05:30"
    assert _due(db, T.isoformat()) == []


def test_text_order_matches_time_order_across_microseconds(db):
    times = [T, T.replace(microsecond=1), T.replace(microsecond=999999), ist(12, 18, 32)]
    db.executemany("INSERT INTO leads VALUES ('x', ?)", [(to_db(t),) for t in reversed(times)])
    stored = [from_db(r[0]) for r in db.execute(
        "SELECT ready_at_sim FROM leads WHERE lead_id = 'x' ORDER BY ready_at_sim")]
    assert stored == times
