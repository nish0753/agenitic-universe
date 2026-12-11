"""Progress snapshot (/status + periodic log line) and the stall watchdog.

Every number here is DERIVED at call time: journal counts, lead states, live attempts.
`blocked_by` is a snapshot (first blocking gate per non-final lead, now), not a running
counter, so a restart cannot make it wrong (architecture.md, the counter rule).
"""
from __future__ import annotations

import sqlite3
import time
from collections import Counter
from datetime import datetime
from typing import Callable

from solution.domain.gates import first_blocking_gate
from solution.domain.models import FINAL_STATES, Rules
from solution.domain.scheduling import next_dialable_at
from solution.store.db import LIVE
from solution.store.queries import build_lead_view, journal_counts
from solution.store.times import to_db

_FINAL_SQL = "(" + ",".join(f"'{s.value}'" for s in FINAL_STATES) + ")"
DIALABLE = "dialable"


def _non_final(conn: sqlite3.Connection):
    return conn.execute(f"SELECT campaign_id, lead_id FROM leads WHERE state NOT IN {_FINAL_SQL}"
                        " ORDER BY campaign_id, lead_id").fetchall()


def blocked_by(conn: sqlite3.Connection, now: datetime, rules: Rules) -> dict[str, int]:
    """For each non-final lead, the first gate stopping a dial right now."""
    c = Counter()
    for r in _non_final(conn):
        gate = first_blocking_gate(build_lead_view(conn, r["campaign_id"], r["lead_id"], rules), now, rules)
        c[gate.value if gate else DIALABLE] += 1
    return dict(sorted(c.items()))


def snapshot(conn: sqlite3.Connection, now: datetime, rules: Rules) -> dict:
    states: dict[str, dict[str, int]] = {}
    for r in conn.execute("SELECT campaign_id, state, COUNT(*) AS n FROM leads"
                          " GROUP BY campaign_id, state ORDER BY campaign_id, state"):
        states.setdefault(r["campaign_id"], {})[r["state"]] = r["n"]
    live = {r["status"]: r["n"] for r in conn.execute(
        f"SELECT status, COUNT(*) AS n FROM attempts WHERE status IN {LIVE} GROUP BY status")}
    return {"sim_now": to_db(now), "campaigns": states, "live_attempts": live,
            "journal": journal_counts(conn), "blocked_by": blocked_by(conn, now, rules)}


class StallWatchdog:
    """"Nothing is happening when something should."

    Progress signal: conn.total_changes (any committed write by this process). A stall is
    > threshold real seconds without one, while no attempt is live (live ones are the
    resolver's business) and some non-final lead is timing-and-window dialable now.
    Reports once per stall episode; any progress re-arms it.
    """

    def __init__(self, threshold_real_s: float, real_now: Callable[[], float] = time.monotonic):
        self.threshold = threshold_real_s
        self.real_now = real_now
        self._changes = -1
        self._since = real_now()
        self._reported = False

    def check(self, conn: sqlite3.Connection, now: datetime, rules: Rules) -> dict | None:
        changes = conn.total_changes
        if changes != self._changes:
            self._changes, self._since, self._reported = changes, self.real_now(), False
            return None
        if self._reported or self.real_now() - self._since <= self.threshold:
            return None
        if conn.execute(f"SELECT EXISTS (SELECT 1 FROM attempts WHERE status IN {LIVE})").fetchone()[0]:
            return None
        for r in _non_final(conn):
            view = build_lead_view(conn, r["campaign_id"], r["lead_id"], rules)
            at = next_dialable_at(view.ready_at, now, rules.campaign(r["campaign_id"]), rules)
            if at is not None and at <= now:
                gate = first_blocking_gate(view, now, rules)
                self._reported = True
                return {"campaign_id": r["campaign_id"], "lead_id": r["lead_id"],
                        "blocked_by": gate.value if gate else DIALABLE,
                        "stalled_real_s": round(self.real_now() - self._since, 3)}
        return None
