"""Read side of the gates, and the journal. Every count is derived from rows at the
moment it is needed -- nothing here is cached or stored.

The two attempt counts are DIFFERENT functions with different meanings:
  attempts_used     dialing/unknown/active/ended  -> R4 gate, `exhausted` (pessimistic)
  accepted_attempts ended only                    -> final_state.csv `attempts`
They coincide at exit only because exit requires zero live rows. Never swap them.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any, Iterable

from solution.domain.gates import LeadView
from solution.domain.models import COUNTED_STATUSES, LIVE_STATUSES, AttemptStatus, LeadState, Rules
from solution.domain.scheduling import PRIORITY
from solution.store.db import JOURNAL_KINDS
from solution.store.times import from_db, to_db


def _sql_set(values: Iterable[str]) -> str:
    """('a','b') literal from a domain status set, so SQL and domain share one definition."""
    return "(" + ",".join(f"'{v}'" for v in sorted(values)) + ")"


LIVE_SQL = _sql_set(LIVE_STATUSES)
COUNTED_SQL = _sql_set(COUNTED_STATUSES)
DIALABLE_SQL = _sql_set(PRIORITY)  # the non-final states
# Generated from domain.scheduling.PRIORITY so SQL and priority_key share one definition.
PRIORITY_SQL = "CASE state " + " ".join(
    f"WHEN '{state}' THEN {rank}" for state, rank in sorted(PRIORITY.items(), key=lambda kv: kv[1])
) + " END"


# --------------------------------------------------------------------------- attempt counts
def attempts_used(conn: sqlite3.Connection, campaign_id: str, lead_id: str) -> int:
    """R4: attempts that count against max_attempts, ambiguous ones included."""
    return conn.execute(
        f"SELECT COUNT(*) FROM attempts WHERE campaign_id = ? AND lead_id = ? AND status IN {COUNTED_SQL}",
        (campaign_id, lead_id),
    ).fetchone()[0]


def accepted_attempts(conn: sqlite3.Connection, campaign_id: str, lead_id: str) -> int:
    """final_state.csv `attempts`: calls the provider accepted and that have ended."""
    return conn.execute(
        "SELECT COUNT(*) FROM attempts WHERE campaign_id = ? AND lead_id = ? AND status = ?",
        (campaign_id, lead_id, AttemptStatus.ENDED.value),
    ).fetchone()[0]


# --------------------------------------------------------------------------- candidates
def tenant_inflight_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """Live attempts per tenant (tenants with none are absent)."""
    return {row["tenant_id"]: row["n"] for row in conn.execute(
        f"SELECT tenant_id, COUNT(*) AS n FROM attempts WHERE status IN {LIVE_SQL} GROUP BY tenant_id")}


def claimable_leads(conn: sqlite3.Connection, now: datetime, open_campaigns: Iterable[str],
                    tenants_with_room: Iterable[str], rules: Rules) -> list[tuple[str, str]]:
    """(campaign_id, lead_id) worth gating now, best first.

    A PRE-FILTER, NOT THE AUTHORITY. It narrows by state, ready_at, open campaign and
    tenant-with-room so we build LeadViews only for real candidates. The caller must
    still run first_blocking_gate on every candidate and rebuild the view after every
    claim: a tenant can fill up mid-pass, and phone/DND/attempt gates are not checked
    here. Dropping the gate because "SQL already filtered" breaks R2 silently.

    No LIMIT: with a limit, a full tenant or a closed window at the head of the order
    could starve the other tenant (head-of-line blocking).
    """
    room = set(tenants_with_room)
    campaigns = sorted(c for c in open_campaigns if rules.campaign(c).tenant_id in room)
    if not campaigns:
        return []
    marks = ",".join("?" * len(campaigns))
    rows = conn.execute(
        f"""SELECT campaign_id, lead_id FROM leads
            WHERE state IN {DIALABLE_SQL}
              AND (ready_at_sim IS NULL OR ready_at_sim <= ?)
              AND campaign_id IN ({marks})
            ORDER BY {PRIORITY_SQL}, ready_at_sim, campaign_id, lead_id""",
        (to_db(now), *campaigns),
    )
    return [(r["campaign_id"], r["lead_id"]) for r in rows]


def next_attempt_no(conn: sqlite3.Connection, campaign_id: str, lead_id: str) -> int:
    """The attempt number to claim next.

    If the lead has a not_placed row (at most one -- enforced by one_not_placed_per_lead),
    re-arm that number: same request_id, never a try counter. Otherwise max + 1.
    """
    row = conn.execute(
        "SELECT attempt_no FROM attempts WHERE campaign_id = ? AND lead_id = ? AND status = ?",
        (campaign_id, lead_id, AttemptStatus.NOT_PLACED.value),
    ).fetchone()
    if row is not None:
        return row["attempt_no"]
    return conn.execute(
        "SELECT COALESCE(MAX(attempt_no), 0) + 1 FROM attempts WHERE campaign_id = ? AND lead_id = ?",
        (campaign_id, lead_id),
    ).fetchone()[0]


# --------------------------------------------------------------------------- gate snapshot
def build_lead_view(conn: sqlite3.Connection, campaign_id: str, lead_id: str, rules: Rules) -> LeadView:
    """Snapshot of one lead and the live state around it, for domain.gates.

    Call it again after every claim in the same pass: tenant_inflight changes.
    """
    lead = conn.execute(
        "SELECT phone, state, ready_at_sim FROM leads WHERE campaign_id = ? AND lead_id = ?",
        (campaign_id, lead_id),
    ).fetchone()
    if lead is None:
        raise LookupError(f"no lead {campaign_id}:{lead_id}")
    phone = lead["phone"]
    tenant_id = rules.tenant_of(campaign_id).tenant_id  # current config (D4)

    def exists(sql: str, params: tuple) -> bool:
        return conn.execute(f"SELECT EXISTS ({sql})", params).fetchone()[0] == 1

    return LeadView(
        campaign_id=campaign_id,
        lead_id=lead_id,
        state=LeadState(lead["state"]),
        ready_at=from_db(lead["ready_at_sim"]),
        attempts_used=attempts_used(conn, campaign_id, lead_id),
        lead_has_live_call=exists(
            f"SELECT 1 FROM attempts WHERE campaign_id = ? AND lead_id = ? AND status IN {LIVE_SQL}",
            (campaign_id, lead_id)),
        phone_is_dnd=exists("SELECT 1 FROM dnd_phones WHERE phone = ?", (phone,)),
        phone_has_live_call=exists(
            f"SELECT 1 FROM attempts WHERE phone = ? AND status IN {LIVE_SQL}", (phone,)),
        tenant_inflight=conn.execute(
            f"SELECT COUNT(*) FROM attempts WHERE tenant_id = ? AND status IN {LIVE_SQL}",
            (tenant_id,)).fetchone()[0],
    )


# --------------------------------------------------------------------------- journal
def append_journal(conn: sqlite3.Connection, at: datetime, kind: str, *,
                   request_id: str | None = None, campaign_id: str | None = None,
                   lead_id: str | None = None, detail: dict[str, Any] | None = None) -> None:
    """Append one journal row. Call it INSIDE the transaction of the change it describes."""
    conn.execute(
        "INSERT INTO journal (at_sim, kind, request_id, campaign_id, lead_id, detail)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (to_db(at), kind, request_id, campaign_id, lead_id,
         None if detail is None else json.dumps(detail, sort_keys=True)),
    )


def journal_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """Count per journal kind, every kind present (0 if none). Survives kill -9."""
    counts = dict.fromkeys(JOURNAL_KINDS, 0)
    for row in conn.execute("SELECT kind, COUNT(*) AS n FROM journal GROUP BY kind"):
        counts[row["kind"]] = row["n"]
    return counts
