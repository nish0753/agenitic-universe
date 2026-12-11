"""The database refuses states the gates should never produce."""
import sqlite3
import uuid
from pathlib import Path

import pytest

from solution.store.db import (
    JOURNAL_KINDS, SCHEMA_VERSION, SchemaVersionMismatch, connect, meta_get, meta_set,
    reset_dispatch_state, transaction,
)
from solution.store.times import to_db
from solution.tests.conftest import ist

NOW = to_db(ist(12, 17, 30))
SHARED_PHONE = "+919000000001"


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "data" / "dispatcher.sqlite")
    c.executemany(
        "INSERT INTO leads (campaign_id, lead_id, phone) VALUES (?, ?, ?)",
        [("c_acme_renewals", "ren_0001", SHARED_PHONE),
         ("c_acme_feedback", "fb_0001", SHARED_PHONE),
         ("c_acme_renewals", "ren_0002", "+919000000002")],
    )
    yield c
    c.close()


def _attempt(conn, campaign_id, lead_id, attempt_no, phone, status="dialing", request_id=None):
    conn.execute(
        "INSERT INTO attempts (request_id, campaign_id, lead_id, attempt_no, tenant_id, phone,"
        " status, dialed_at_sim) VALUES (?, ?, ?, ?, 'acme_insurance', ?, ?, ?)",
        (request_id or f"{campaign_id}:{lead_id}:{attempt_no}",
         campaign_id, lead_id, attempt_no, phone, status, NOW),
    )


# ----------------------------------------------------------------- connection
def test_pragmas_read_back(conn):
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def test_creates_parent_directory(tmp_path):
    connect(tmp_path / "new" / "dir" / "x.sqlite").close()
    assert (tmp_path / "new" / "dir" / "x.sqlite").exists()


def test_reopen_keeps_data_and_does_not_recreate_schema(tmp_path):
    path = tmp_path / "d.sqlite"
    c = connect(path)
    c.execute("INSERT INTO leads (campaign_id, lead_id, phone) VALUES ('c', 'l', 'p')")
    c.close()
    c = connect(path)  # simulated restart
    assert c.execute("SELECT COUNT(*) FROM leads").fetchone()[0] == 1
    c.close()


def test_reset_dispatch_state_removes_db_sidecars_and_output(tmp_path):
    db_path = tmp_path / "d.sqlite"
    out_path = tmp_path / "final_state.csv"
    db_path.write_text("db")
    Path(str(db_path) + "-wal").write_text("wal")
    Path(str(db_path) + "-shm").write_text("shm")
    out_path.write_text("csv")
    out_path.with_name(out_path.name + ".tmp").write_text("tmp")

    reset_dispatch_state(db_path, out_path)

    assert not db_path.exists()
    assert not Path(str(db_path) + "-wal").exists()
    assert not Path(str(db_path) + "-shm").exists()
    assert not out_path.exists()
    assert not out_path.with_name(out_path.name + ".tmp").exists()


def test_schema_version_mismatch_refuses(tmp_path):
    path = tmp_path / "d.sqlite"
    c = connect(path)
    c.execute("PRAGMA user_version = 99")
    c.close()
    with pytest.raises(SchemaVersionMismatch, match="--reset"):
        connect(path)


def test_failed_schema_creation_leaves_nothing_behind(tmp_path, monkeypatch):
    """Crash mid-DDL must not leave half a schema stamped as version 0 or 1."""
    import solution.store.db as db
    path = tmp_path / "d.sqlite"
    monkeypatch.setattr(db, "SCHEMA", db.SCHEMA + "\nCREATE TABLE broken (;")
    with pytest.raises(sqlite3.OperationalError):
        db.connect(path)
    raw = sqlite3.connect(path)
    assert raw.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0] == 0
    assert raw.execute("PRAGMA user_version").fetchone()[0] == 0
    raw.close()
    monkeypatch.undo()
    db.connect(path).close()  # and a clean retry succeeds


# ----------------------------------------------------------------- transactions
def test_commit_is_visible_to_another_connection(tmp_path):
    path = tmp_path / "d.sqlite"
    writer, reader = connect(path), connect(path)
    with transaction(writer):
        writer.execute("INSERT INTO leads (campaign_id, lead_id, phone) VALUES ('c', 'l', 'p')")
    assert reader.execute("SELECT COUNT(*) FROM leads").fetchone()[0] == 1


def test_exception_rolls_back(conn):
    with pytest.raises(RuntimeError):
        with transaction(conn):
            meta_set(conn, "k", "v")
            raise RuntimeError("die mid-transaction")
    assert meta_get(conn, "k") is None


def test_nested_transaction_is_an_error(conn):
    with pytest.raises(sqlite3.OperationalError):
        with transaction(conn):
            with transaction(conn):
                pass


def test_meta_set_overwrites(conn):
    meta_set(conn, "provider_run_id", "1.0")
    meta_set(conn, "provider_run_id", "2.0")
    assert meta_get(conn, "provider_run_id") == "2.0"


# ----------------------------------------------------------------- request_id derivation (invariant 8)
def test_derived_request_id_is_accepted(conn):
    _attempt(conn, "c_acme_renewals", "ren_0002", 1, "+919000000002")


@pytest.mark.parametrize("bad_id", [
    "c_acme_renewals:ren_0002:1:retry2",   # try counter
    "c_acme_renewals:ren_0002:01",         # zero-padded attempt_no
    str(uuid.uuid4()),                     # random id
])
def test_non_derived_request_id_is_refused(conn, bad_id):
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        _attempt(conn, "c_acme_renewals", "ren_0002", 1, "+919000000002", request_id=bad_id)


def test_attempt_no_must_be_a_positive_integer(conn):
    with pytest.raises(sqlite3.IntegrityError):
        _attempt(conn, "c_acme_renewals", "ren_0002", 0, "+919000000002")


# ----------------------------------------------------------------- enums
def test_unknown_attempt_status_is_refused(conn):
    with pytest.raises(sqlite3.IntegrityError):
        _attempt(conn, "c_acme_renewals", "ren_0002", 1, "+919000000002", status="pending")


def test_unknown_lead_state_is_refused(conn):
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE leads SET state = 'quarantined' WHERE lead_id = 'ren_0002'")


def test_attempt_for_unknown_lead_is_refused(conn):
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        _attempt(conn, "c_acme_renewals", "ren_9999", 1, "+919000000009")


def test_journal_accepts_exactly_the_nine_kinds(conn):
    for kind in JOURNAL_KINDS:
        conn.execute("INSERT INTO journal (at_sim, kind) VALUES (?, ?)", (NOW, kind))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO journal (at_sim, kind) VALUES (?, 'oops')", (NOW,))
    assert len(JOURNAL_KINDS) == 9


# ----------------------------------------------------------------- partial unique indexes
def test_one_live_call_per_phone_across_campaigns(conn):
    """R3 backstop: the 15 shared acme phones."""
    _attempt(conn, "c_acme_renewals", "ren_0001", 1, SHARED_PHONE, status="active")
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        _attempt(conn, "c_acme_feedback", "fb_0001", 1, SHARED_PHONE)


def test_phone_is_free_again_once_the_call_ended(conn):
    _attempt(conn, "c_acme_renewals", "ren_0001", 1, SHARED_PHONE, status="active")
    conn.execute("UPDATE attempts SET status = 'ended' WHERE request_id = 'c_acme_renewals:ren_0001:1'")
    _attempt(conn, "c_acme_feedback", "fb_0001", 1, SHARED_PHONE)


@pytest.mark.parametrize("live", ["dialing", "unknown", "active"])
def test_one_live_attempt_per_lead(conn, live):
    _attempt(conn, "c_acme_renewals", "ren_0002", 1, "+919000000002", status=live)
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        _attempt(conn, "c_acme_renewals", "ren_0002", 2, "+919000000002")


def test_not_placed_row_holds_nothing(conn):
    _attempt(conn, "c_acme_renewals", "ren_0001", 1, SHARED_PHONE, status="not_placed")
    _attempt(conn, "c_acme_feedback", "fb_0001", 1, SHARED_PHONE)  # phone not held


# ----------------------------------------------------------------- schema v2 (step 3)
def test_v1_database_is_refused(tmp_path):
    path = tmp_path / "d.sqlite"
    connect(path).execute("PRAGMA user_version = 1")
    with pytest.raises(SchemaVersionMismatch):
        connect(path)


def test_at_most_one_not_placed_row_per_lead(conn):
    _attempt(conn, "c_acme_renewals", "ren_0002", 1, "+919000000002", status="not_placed")
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        _attempt(conn, "c_acme_renewals", "ren_0002", 2, "+919000000002", status="not_placed")


def test_rearm_then_a_later_not_placed_is_allowed(conn):
    _attempt(conn, "c_acme_renewals", "ren_0002", 1, "+919000000002", status="not_placed")
    conn.execute("UPDATE attempts SET status = 'ended' WHERE request_id = 'c_acme_renewals:ren_0002:1'")
    _attempt(conn, "c_acme_renewals", "ren_0002", 2, "+919000000002", status="not_placed")


def test_not_placed_and_live_rows_coexist_for_different_leads(conn):
    _attempt(conn, "c_acme_renewals", "ren_0001", 1, SHARED_PHONE, status="not_placed")
    _attempt(conn, "c_acme_renewals", "ren_0002", 1, "+919000000002", status="not_placed")


def test_journal_rows_cannot_be_updated_or_deleted(conn):
    conn.execute("INSERT INTO journal (at_sim, kind) VALUES (?, 'rejection')", (NOW,))
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE journal SET kind = 'webhook_applied'")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM journal")
    assert conn.execute("SELECT kind FROM journal").fetchall()[0][0] == "rejection"


def test_claimable_index_exists(conn):
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert {"leads_claimable", "one_not_placed_per_lead", "one_live_call_per_phone",
            "one_live_call_per_lead"} <= names
