"""compare.diff_leads: pure, offline."""
from solution.tools.compare import diff_leads


def ours(**over):
    row = {"campaign_id": "c", "lead_id": "l1", "final_state": "completed", "attempts": "2",
           "last_status": "completed", "last_disposition": "interested"}
    row.update(over)
    return {("c", row["lead_id"]): row}


def theirs(**over):
    p = {"campaign_id": "c", "lead_id": "l1", "expected_state": "completed", "attempts": 2,
         "last_status": "completed", "last_disposition": "interested"}
    p.update(over)
    return [p]


def test_identical_is_clean():
    assert diff_leads(ours(), theirs()) == []


def test_each_field_is_compared():
    d = diff_leads(ours(final_state="exhausted", attempts="3"), theirs(expected_state="incomplete"))
    assert {(m["field"], m["ours"], m["provider"]) for m in d} == {
        ("final_state", "exhausted", "incomplete"), ("attempts", "3", "2")}


def test_empty_disposition_matches_null():
    assert diff_leads(ours(last_disposition=""), theirs(last_disposition=None)) == []


def test_missing_leads_reported_on_both_sides():
    d = diff_leads(ours(lead_id="l2"), theirs())
    assert {(m["lead_id"], m["field"]) for m in d} == {("l1", "presence"), ("l2", "presence")}
