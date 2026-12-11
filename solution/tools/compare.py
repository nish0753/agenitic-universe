"""Diff final_state.csv against the provider's /admin/leads and print /admin/report.

    python -m solution.tools.compare [--csv final_state.csv] [--provider http://127.0.0.1:8099]

Exit 0 only if every lead matches AND violation_count is 0. The diff itself is pure
(`diff_leads`) so it is tested offline.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

import httpx

FIELDS = ("final_state", "attempts", "last_status", "last_disposition")


def read_csv(path: Path) -> dict[tuple[str, str], dict]:
    with open(path, newline="", encoding="utf-8") as fh:
        return {(r["campaign_id"], r["lead_id"]): r for r in csv.DictReader(fh)}


def diff_leads(ours: dict[tuple[str, str], dict], provider: list[dict]) -> list[dict]:
    """Every disagreement, one dict per (lead, field); missing leads on either side included."""
    theirs = {(p["campaign_id"], p["lead_id"]): {
        "final_state": p["expected_state"], "attempts": str(p["attempts"]),
        "last_status": p["last_status"] or "", "last_disposition": p["last_disposition"] or ""}
        for p in provider}
    out = []
    for key in sorted(ours.keys() | theirs.keys()):
        cid, lid = key
        if key not in theirs or key not in ours:
            out.append({"campaign_id": cid, "lead_id": lid, "field": "presence",
                        "ours": key in ours, "provider": key in theirs})
            continue
        for f in FIELDS:
            a, b = str(ours[key][f] or ""), theirs[key][f]
            if a != b:
                out.append({"campaign_id": cid, "lead_id": lid, "field": f, "ours": a, "provider": b})
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m solution.tools.compare")
    ap.add_argument("--csv", type=Path, default=Path("final_state.csv"))
    ap.add_argument("--provider", default="http://127.0.0.1:8099")
    ap.add_argument("--show", type=int, default=20, help="mismatches to print")
    a = ap.parse_args(argv)

    with httpx.Client(base_url=a.provider, timeout=10) as http:
        leads = http.get("/admin/leads").raise_for_status().json()
        report = http.get("/admin/report").raise_for_status().json()
    mismatches = diff_leads(read_csv(a.csv), leads)

    for m in mismatches[:a.show]:
        print("MISMATCH", json.dumps(m))
    summary = {k: report.get(k) for k in ("sim_now", "calls_total", "calls_active", "calls_by_status",
                                          "violation_count", "violations_by_type", "max_concurrency_seen",
                                          "callback_lateness_minutes", "webhooks")}
    summary["leads_compared"] = len(leads)
    summary["mismatches"] = len(mismatches)
    print(json.dumps(summary, indent=2))
    return 0 if not mismatches and report.get("violation_count") == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
