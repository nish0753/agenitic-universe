"""Load the leads into the database, idempotently.

Runs on every start. The first run inserts every lead as `pending` and records the
fixtures hash; every later run (e.g. after kill -9) inserts nothing and changes
nothing, so progress is never reset. Leads and hash are written in ONE transaction:
a crash mid-load leaves all or nothing.

If the lead data changed under a database that already holds progress, refuse rather
than mix old and new: the provider loaded its own copy of the fixtures at its start,
so the only coherent fix is a new provider run and --reset.
"""
from __future__ import annotations

import sqlite3
from typing import Iterable

from solution.config import LeadRow
from solution.store.db import meta_get, meta_set, transaction

FIXTURES_HASH_KEY = "fixtures_hash"


class FixturesChanged(RuntimeError):
    """The lead fixtures differ from the ones this database was loaded from."""


def load_fixtures(conn: sqlite3.Connection, leads: Iterable[LeadRow], fixtures_hash: str) -> int:
    """Insert missing leads; return how many rows were inserted (0 on every re-run)."""
    leads = list(leads)
    with transaction(conn):
        stored = meta_get(conn, FIXTURES_HASH_KEY)
        if stored is not None and stored != fixtures_hash:
            raise FixturesChanged(
                "lead fixtures changed since this database was loaded "
                f"(stored {stored[:12]}…, now {fixtures_hash[:12]}…); "
                "restart the provider and run with --reset")
        inserted = 0
        for lead in leads:
            cur = conn.execute(
                "INSERT INTO leads (campaign_id, lead_id, phone) VALUES (?, ?, ?) "
                "ON CONFLICT (campaign_id, lead_id) DO NOTHING",
                (lead.campaign_id, lead.lead_id, lead.phone),
            )
            inserted += cur.rowcount
        total = conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0]
        if total != len(leads):
            raise FixturesChanged(f"database holds {total} leads, fixtures have {len(leads)}; run with --reset")
        if stored is None:
            meta_set(conn, FIXTURES_HASH_KEY, fixtures_hash)
    return inserted
