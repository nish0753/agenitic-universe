"""SQLite connection, transactions and schema.

- WAL survives kill -9 (committed data is in the kernel's hands); synchronous=FULL also
  covers OS crash / power loss for one fsync per commit.
- isolation_level=None turns off Python's implicit transactions. Every write goes
  through transaction(): BEGIN IMMEDIATE ... COMMIT. The dial-path fence is that COMMIT.
- The schema is a second line of defence: CHECKs and partial unique indexes make the
  database refuse states our gates should never produce (R3, at-most-once, request_id
  derivation). A gate bug then surfaces as IntegrityError here, not as a violation at
  the provider.
- No migrations: a schema version mismatch refuses to start (use --reset).
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from solution.config import REPO_ROOT

# data/ and *.sqlite* are both gitignored, so the DB, its -wal/-shm sidecars and the
# lock file can never be committed. (A *.db name would leave -wal/-shm un-ignored.)
DEFAULT_DB = REPO_ROOT / "data" / "dispatcher.sqlite"

SCHEMA_VERSION = 2  # v2 (step 3): leads_claimable, one_not_placed_per_lead, journal triggers

LIVE = "('dialing','unknown','active')"

JOURNAL_KINDS = (
    "webhook_applied",
    "webhook_duplicate",
    "webhook_bad_signature",
    "webhook_unknown_request",
    "rejection",
    "unrecognised_result",
    "ambiguous_resolved",
    "lost_webhook_recovered",
    "recovery_pass",
)

SCHEMA = f"""
CREATE TABLE meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Leads: no tenant_id (derived from current config), no customer_name (unused PII).
CREATE TABLE leads (
    campaign_id  TEXT NOT NULL,
    lead_id      TEXT NOT NULL,
    phone        TEXT NOT NULL,          -- verbatim from the CSV
    state        TEXT NOT NULL DEFAULT 'pending' CHECK (state IN
                 ('pending','retry_wait','callback_wait','completed','exhausted','dnd_blocked')),
    ready_at_sim TEXT,                   -- store.times format
    PRIMARY KEY (campaign_id, lead_id)
);
CREATE INDEX leads_by_phone ON leads (phone);
-- Candidate pre-filter (queries.claimable_leads): state, then ready_at.
CREATE INDEX leads_claimable ON leads (state, ready_at_sim);

-- One row per logical attempt. request_id is DERIVED: the CHECK makes a try counter,
-- a zero-padded attempt_no or a random id a database error.
CREATE TABLE attempts (
    request_id      TEXT PRIMARY KEY,
    campaign_id     TEXT NOT NULL,
    lead_id         TEXT NOT NULL,
    attempt_no      INTEGER NOT NULL CHECK (typeof(attempt_no) = 'integer' AND attempt_no >= 1),
    tenant_id       TEXT NOT NULL,       -- historical fact at dial time; R2 groups by it
    phone           TEXT NOT NULL,
    status          TEXT NOT NULL CHECK (status IN
                    ('dialing','unknown','active','ended','not_placed')),
    http_status     INTEGER,             -- non-null => the provider's handler returned
    call_sid        TEXT,
    dialed_at_sim   TEXT NOT NULL,
    ended_at_sim    TEXT,
    result_status   TEXT,
    disposition     TEXT,                -- exactly as received
    callback_at_sim TEXT,
    CHECK (request_id = campaign_id || ':' || lead_id || ':' || attempt_no),
    UNIQUE (campaign_id, lead_id, attempt_no),
    FOREIGN KEY (campaign_id, lead_id) REFERENCES leads (campaign_id, lead_id)
);
-- R3 backstop: never two live calls to one phone, across all campaigns.
CREATE UNIQUE INDEX one_live_call_per_phone ON attempts (phone) WHERE status IN {LIVE};
-- At-most-once backstop: never two live attempts for one lead.
CREATE UNIQUE INDEX one_live_call_per_lead ON attempts (campaign_id, lead_id) WHERE status IN {LIVE};
-- Attempt numbering: at most one not_placed row per lead (always its highest attempt_no),
-- which is re-armed rather than followed by a new number.
CREATE UNIQUE INDEX one_not_placed_per_lead ON attempts (campaign_id, lead_id) WHERE status = 'not_placed';
-- R2: live attempts per tenant.
CREATE INDEX attempts_by_tenant_status ON attempts (tenant_id, status);

-- R8: the single answer to "is this phone DND?". A fact, not a counter.
CREATE TABLE dnd_phones (
    phone      TEXT PRIMARY KEY,
    dnd_at_sim TEXT NOT NULL,
    source     TEXT NOT NULL             -- request_id, or 'provider_rejection'
);

-- Append-only. Every count we report is derived from here, and each row is written in
-- the same transaction as the state change it describes.
CREATE TABLE journal (
    id          INTEGER PRIMARY KEY,
    at_sim      TEXT NOT NULL,
    kind        TEXT NOT NULL CHECK (kind IN ({", ".join(f"'{k}'" for k in JOURNAL_KINDS)})),
    request_id  TEXT,
    campaign_id TEXT,
    lead_id     TEXT,
    detail      TEXT                     -- JSON
);
CREATE INDEX journal_by_kind ON journal (kind);
-- Append-only, enforced by the database rather than by comment. (--reset deletes the file.)
CREATE TRIGGER journal_no_update BEFORE UPDATE ON journal
BEGIN SELECT RAISE(ABORT, 'journal is append-only'); END;
CREATE TRIGGER journal_no_delete BEFORE DELETE ON journal
BEGIN SELECT RAISE(ABORT, 'journal is append-only'); END;
"""


class SchemaVersionMismatch(RuntimeError):
    """The DB was created by a different schema version. Run with --reset."""


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """BEGIN IMMEDIATE ... COMMIT, or ROLLBACK if the block raises. Not re-entrant:
    a nested call raises, which is what we want (a hidden nested txn is a bug)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def _init_schema(conn: sqlite3.Connection) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version == SCHEMA_VERSION:
        return
    if version != 0:
        raise SchemaVersionMismatch(
            f"database schema version {version}, code expects {SCHEMA_VERSION}; run with --reset")
    # Fresh database: create everything and stamp the version in ONE transaction.
    # executescript, not split(";"): SQL comments may contain semicolons. BEGIN/COMMIT
    # live inside the script because executescript would otherwise commit implicitly.
    try:
        conn.executescript(
            f"BEGIN IMMEDIATE;\n{SCHEMA}\nPRAGMA user_version = {SCHEMA_VERSION};\nCOMMIT;")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def connect(path: Path | str = DEFAULT_DB) -> sqlite3.Connection:
    """Open (creating if needed) the dispatcher database, ready to use."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = FULL")
    conn.execute("PRAGMA foreign_keys = ON")
    _init_schema(conn)
    return conn


def meta_get(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return None if row is None else row["value"]


def meta_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) "
        "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def reset_dispatch_state(db_path: Path | str, out_path: Path | str) -> None:
    """Remove dispatcher state and output before a fresh provider run."""
    db_path = Path(db_path)
    out_path = Path(out_path)
    for path in (
        db_path,
        Path(str(db_path) + "-wal"),
        Path(str(db_path) + "-shm"),
        out_path,
        out_path.with_name(out_path.name + ".tmp"),
    ):
        path.unlink(missing_ok=True)
