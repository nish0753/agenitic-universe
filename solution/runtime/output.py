"""final_state.csv, written atomically (temp file in the same dir, fsync, os.replace).

A kill -9 mid-write leaves the previous file (or none) plus a stray `.tmp` sibling:
never a truncated CSV. The next successful write overwrites the .tmp.
"""
from __future__ import annotations

import csv
import os
import sqlite3
from pathlib import Path

from solution.domain.models import AttemptStatus, FINAL_STATES

HEADER = ["campaign_id", "lead_id", "final_state", "attempts", "last_status", "last_disposition"]
DEFAULT_OUT = Path("final_state.csv")

_ROWS_SQL = f"""
SELECT l.campaign_id, l.lead_id, l.state AS final_state,
       (SELECT COUNT(*) FROM attempts a
         WHERE a.campaign_id = l.campaign_id AND a.lead_id = l.lead_id
           AND a.status = '{AttemptStatus.ENDED.value}') AS attempts,
       last.result_status AS last_status, last.disposition AS last_disposition
FROM leads l
LEFT JOIN attempts last
  ON last.campaign_id = l.campaign_id AND last.lead_id = l.lead_id
 AND last.attempt_no = (SELECT MAX(attempt_no) FROM attempts e
                         WHERE e.campaign_id = l.campaign_id AND e.lead_id = l.lead_id
                           AND e.status = '{AttemptStatus.ENDED.value}')
ORDER BY l.campaign_id, l.lead_id
"""


class NotFinished(RuntimeError):
    """Refuse to write a CSV that claims a non-final state."""


def final_rows(conn: sqlite3.Connection) -> list[list]:
    finals = {s.value for s in FINAL_STATES}
    rows = []
    for r in conn.execute(_ROWS_SQL):
        if r["final_state"] not in finals:
            raise NotFinished(f"{r['campaign_id']}:{r['lead_id']} is {r['final_state']}")
        rows.append([r["campaign_id"], r["lead_id"], r["final_state"], r["attempts"],
                     r["last_status"] or "", r["last_disposition"] or ""])
    return rows


def write_final_state(conn: sqlite3.Connection, out: Path = DEFAULT_OUT) -> int:
    rows = final_rows(conn)  # raises before touching the file
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow(HEADER)
        w.writerows(rows)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, out)
    return len(rows)
