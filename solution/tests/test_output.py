"""final_state.csv: contract shape, last ENDED call, atomic replace, refusal when unfinished."""
import csv
import os

import pytest

from solution.runtime.output import HEADER, NotFinished, write_final_state
from solution.store.db import connect
from solution.store.times import to_db
from solution.tests.conftest import ist


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "d.sqlite")
    for cid, lid in [("c_b", "l2"), ("c_b", "l1"), ("c_a", "l9")]:
        c.execute("INSERT INTO leads (campaign_id, lead_id, phone, state)"
                  " VALUES (?, ?, ?, 'pending')", (cid, lid, f"+91{lid}"))
    return c


def attempt(c, cid, lid, n, status, result=None, disp=None):
    c.execute("INSERT INTO attempts (request_id, campaign_id, lead_id, attempt_no, tenant_id, phone,"
              " status, dialed_at_sim, result_status, disposition) VALUES (?,?,?,?, 't', ?, ?, ?, ?, ?)",
              (f"{cid}:{lid}:{n}", cid, lid, n, f"+91{lid}", status, to_db(ist(12, 10, n)), result, disp))


def read(path):
    with open(path, newline="") as fh:
        return list(csv.reader(fh))


def test_rows_sorted_with_counts_and_last_ended_call(conn, tmp_path):
    attempt(conn, "c_b", "l1", 1, "ended", "no_answer", None)
    attempt(conn, "c_b", "l1", 2, "ended", "completed", "interested")
    attempt(conn, "c_b", "l2", 1, "ended", "busy", None)
    attempt(conn, "c_b", "l2", 2, "not_placed")          # not an attempt; not "last"
    conn.execute("UPDATE leads SET state = 'completed' WHERE lead_id = 'l1'")
    conn.execute("UPDATE leads SET state = 'exhausted' WHERE lead_id = 'l2'")
    conn.execute("UPDATE leads SET state = 'dnd_blocked' WHERE lead_id = 'l9'")
    out = tmp_path / "final_state.csv"
    assert write_final_state(conn, out) == 3
    assert read(out) == [HEADER,
                         ["c_a", "l9", "dnd_blocked", "0", "", ""],
                         ["c_b", "l1", "completed", "2", "completed", "interested"],
                         ["c_b", "l2", "exhausted", "1", "busy", ""]]
    assert not (tmp_path / "final_state.csv.tmp").exists()


def test_refuses_to_write_while_a_lead_is_not_final(conn, tmp_path):
    out = tmp_path / "final_state.csv"
    out.write_text("previous\n")
    with pytest.raises(NotFinished):
        write_final_state(conn, out)
    assert out.read_text() == "previous\n"   # untouched


def test_write_is_a_replace_not_an_in_place_rewrite(conn, tmp_path):
    conn.execute("UPDATE leads SET state = 'completed'")
    out = tmp_path / "final_state.csv"
    out.write_text("previous\n")
    before = os.stat(out).st_ino
    write_final_state(conn, out)
    assert os.stat(out).st_ino != before
    assert read(out)[0] == HEADER


def test_write_creates_nested_output_directory(conn, tmp_path):
    conn.execute("UPDATE leads SET state = 'completed'")
    out = tmp_path / "nested" / "reports" / "final_state.csv"

    assert write_final_state(conn, out) == 3
    assert out.exists()
    assert read(out)[0] == HEADER
