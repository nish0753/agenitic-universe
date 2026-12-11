"""Progress snapshot and stall watchdog (fake real-time clock, no sleeping)."""
import pytest

from solution.config import fixtures_hash, load_leads, load_rules
from solution.runtime.progress import DIALABLE, StallWatchdog, blocked_by, snapshot
from solution.store.db import connect
from solution.store.loader import load_fixtures
from solution.store.times import to_db
from solution.tests.conftest import ist

RULES = load_rules()
LEADS = load_leads()
OPEN = ist(12, 17, 30)      # acme + zen windows open (fixture week)
NIGHT = ist(12, 23, 0)


class Tick:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "d.sqlite")
    load_fixtures(c, LEADS, fixtures_hash())
    return c


def test_snapshot_shape_and_totals(conn):
    s = snapshot(conn, OPEN, RULES)
    assert set(s) == {"sim_now", "campaigns", "live_attempts", "journal", "blocked_by"}
    assert sum(n for c in s["campaigns"].values() for n in c.values()) == len(LEADS)
    assert s["live_attempts"] == {}
    assert sum(s["blocked_by"].values()) == len(LEADS)


def test_blocked_by_is_window_at_night_and_dialable_by_day(conn):
    assert set(blocked_by(conn, NIGHT, RULES)) == {"window"}
    assert DIALABLE in blocked_by(conn, OPEN, RULES)


def test_watchdog_fires_once_after_threshold_when_work_is_dialable(conn):
    tick = Tick()
    wd = StallWatchdog(5.0, real_now=tick)
    assert wd.check(conn, OPEN, RULES) is None      # first sighting = baseline
    tick.t = 5.0
    assert wd.check(conn, OPEN, RULES) is None      # not yet > threshold
    tick.t = 5.1
    hit = wd.check(conn, OPEN, RULES)
    assert hit and hit["blocked_by"] == DIALABLE
    tick.t = 30
    assert wd.check(conn, OPEN, RULES) is None      # once per episode


def test_watchdog_rearms_on_any_db_progress(conn):
    tick = Tick()
    wd = StallWatchdog(5.0, real_now=tick)
    wd.check(conn, OPEN, RULES)
    tick.t = 6
    assert wd.check(conn, OPEN, RULES)
    conn.execute("UPDATE leads SET state = 'completed' WHERE lead_id = 'ren_0001'")
    assert wd.check(conn, OPEN, RULES) is None      # progress resets the timer
    tick.t = 11.1
    assert wd.check(conn, OPEN, RULES)


def test_watchdog_quiet_overnight(conn):
    tick = Tick()
    wd = StallWatchdog(5.0, real_now=tick)
    wd.check(conn, NIGHT, RULES)
    tick.t = 100
    assert wd.check(conn, NIGHT, RULES) is None


def test_watchdog_quiet_while_an_attempt_is_live(conn):
    conn.execute("INSERT INTO attempts (request_id, campaign_id, lead_id, attempt_no, tenant_id, phone,"
                 " status, dialed_at_sim) SELECT 'c_acme_renewals:ren_0001:1', campaign_id, lead_id, 1,"
                 " 'acme_insurance', phone, 'unknown', ? FROM leads WHERE lead_id = 'ren_0001'",
                 (to_db(OPEN),))
    tick = Tick()
    wd = StallWatchdog(5.0, real_now=tick)
    wd.check(conn, OPEN, RULES)
    tick.t = 100
    assert wd.check(conn, OPEN, RULES) is None
