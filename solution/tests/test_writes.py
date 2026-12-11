"""The dial path's state changes against a real database."""
import json
from datetime import timedelta

import pytest

from solution.config import fixtures_hash, load_leads, load_rules
from solution.domain.gates import Gate
from solution.domain.models import CallResult
from solution.provider.outcomes import Accepted, NotPlaced, Rejected, Unknown
from solution.store.db import connect
from solution.store.loader import load_fixtures
from solution.store.queries import accepted_attempts, attempts_used, journal_counts
from solution.store.times import from_db, to_db
from solution.store.writes import apply_result, claim_attempt, make_request_id, record_post_outcome
from solution.tests.conftest import ist

LEADS = load_leads()
RULES = load_rules()
NOW = ist(12, 17, 30)
_by = lambda cid: {l.phone: l for l in LEADS if l.campaign_id == cid}
SHARED = sorted(_by("c_acme_renewals").keys() & _by("c_acme_feedback").keys())[0]
REN, FB = _by("c_acme_renewals")[SHARED], _by("c_acme_feedback")[SHARED]


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "d.sqlite")
    load_fixtures(c, LEADS, fixtures_hash())
    yield c
    c.close()


def _row(conn, request_id):
    return conn.execute("SELECT * FROM attempts WHERE request_id = ?", (request_id,)).fetchone()


def _lead(conn, lead):
    return conn.execute("SELECT state, ready_at_sim FROM leads WHERE campaign_id = ? AND lead_id = ?",
                        (lead.campaign_id, lead.lead_id)).fetchone()


def _claim(conn, lead, now=NOW):
    return claim_attempt(conn, lead.campaign_id, lead.lead_id, RULES, now)


def _end(conn, rid, status="no_answer", disposition=None, ended=NOW + timedelta(minutes=1),
         callback_at=None, call_sid="CA1"):
    return apply_result(conn, rid, CallResult(status, disposition, ended, callback_at), call_sid, ended, RULES)


# ----------------------------------------------------------------- claim = the fence
def test_claim_commits_a_dialing_row_with_derived_id(conn):
    claim = _claim(conn, REN)
    assert claim.request_id == make_request_id(REN.campaign_id, REN.lead_id, 1)
    row = _row(conn, claim.request_id)
    assert (row["status"], row["attempt_no"], row["tenant_id"], row["phone"]) == (
        "dialing", 1, "acme_insurance", SHARED)
    assert row["http_status"] is None and from_db(row["dialed_at_sim"]) == NOW
    assert not conn.in_transaction  # committed: the POST may go out


def test_blocked_claim_writes_nothing(conn):
    _claim(conn, REN)
    claim = _claim(conn, FB)  # same phone, live in the other campaign
    assert claim == type(claim)(None, Gate.PHONE_LIVE)
    assert conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 1


def test_claim_outside_window_is_blocked(conn):
    assert _claim(conn, REN, now=ist(12, 19, 30)).blocked_by == Gate.WINDOW


def test_not_placed_row_is_rearmed_with_the_same_request_id(conn):
    rid = _claim(conn, REN).request_id
    record_post_outcome(conn, rid, NotPlaced(503), NOW, RULES)
    later = NOW + timedelta(minutes=2)
    again = _claim(conn, REN, now=later)
    assert again.request_id == rid and again.attempt_no == 1
    row = _row(conn, rid)
    assert row["status"] == "dialing" and row["http_status"] is None
    assert from_db(row["dialed_at_sim"]) == later
    assert conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 1


# ----------------------------------------------------------------- POST outcomes
def test_accepted_moves_dialing_to_active(conn):
    rid = _claim(conn, REN).request_id
    assert record_post_outcome(conn, rid, Accepted("CA9", 201), NOW, RULES)
    row = _row(conn, rid)
    assert (row["status"], row["call_sid"], row["http_status"]) == ("active", "CA9", 201)


@pytest.mark.parametrize("outcome, status, http", [
    (NotPlaced(503), "not_placed", 503),
    (Unknown(504, "upstream_timeout"), "unknown", 504),
    (Unknown(None, "timeout"), "unknown", None),
])
def test_unplaced_and_ambiguous_outcomes(conn, outcome, status, http):
    rid = _claim(conn, REN).request_id
    record_post_outcome(conn, rid, outcome, NOW, RULES)
    row = _row(conn, rid)
    assert (row["status"], row["http_status"]) == (status, http)


def test_unknown_keeps_the_slot_and_counts_as_an_attempt(conn):
    rid = _claim(conn, REN).request_id
    record_post_outcome(conn, rid, Unknown(None, "timeout"), NOW, RULES)
    assert _claim(conn, FB).blocked_by == Gate.PHONE_LIVE
    assert attempts_used(conn, REN.campaign_id, REN.lead_id) == 1


def test_violation_rejection_is_not_placed_and_journalled(conn):
    rid = _claim(conn, REN).request_id
    record_post_outcome(conn, rid, Rejected("retry_too_early", "earliest=x", 422, {}), NOW, RULES)
    assert _row(conn, rid)["status"] == "not_placed"
    assert journal_counts(conn)["rejection"] == 1
    detail = json.loads(conn.execute("SELECT detail FROM journal").fetchone()[0])
    assert detail == {"error": "retry_too_early", "detail": "earliest=x", "http_status": 422}


def test_non_violation_rejection_is_not_journalled_as_a_violation(conn):
    rid = _claim(conn, REN).request_id
    record_post_outcome(conn, rid, Rejected("unknown_lead", None, 422, {}), NOW, RULES)
    assert _row(conn, rid)["status"] == "not_placed"
    assert journal_counts(conn)["rejection"] == 0


def test_webhook_before_201_is_never_undone(conn):
    """Provider race: the result arrives while our row is still `dialing`."""
    rid = _claim(conn, REN).request_id
    _end(conn, rid, call_sid=None)
    assert record_post_outcome(conn, rid, Accepted("CA7", 201), NOW, RULES) is False
    row = _row(conn, rid)
    assert (row["status"], row["call_sid"], row["http_status"]) == ("ended", "CA7", 201)


# ----------------------------------------------------------------- results
def test_retry_result(conn):
    rid = _claim(conn, REN).request_id
    record_post_outcome(conn, rid, Accepted("CA1", 201), NOW, RULES)
    applied = _end(conn, rid, "busy", ended=ist(12, 17, 32))
    assert applied.outcome == "applied"
    assert tuple(_lead(conn, REN)) == ("retry_wait", to_db(ist(12, 18, 32)))
    assert accepted_attempts(conn, REN.campaign_id, REN.lead_id) == 1
    assert journal_counts(conn)["webhook_applied"] == 1


def test_duplicate_webhook_changes_nothing_but_the_journal(conn):
    rid = _claim(conn, REN).request_id
    _end(conn, rid, "busy")
    before = tuple(_lead(conn, REN)), tuple(_row(conn, rid))
    assert _end(conn, rid, "completed", "interested").outcome == "duplicate"
    assert (tuple(_lead(conn, REN)), tuple(_row(conn, rid))) == before
    assert journal_counts(conn)["webhook_duplicate"] == 1


def test_unknown_request_is_journalled_and_changes_nothing(conn):
    assert _end(conn, "c_acme_renewals:ren_0001:9").outcome == "unknown_request"
    assert journal_counts(conn)["webhook_unknown_request"] == 1


def test_callback_on_final_attempt_is_exhausted(conn):
    # failed -> +15 min retry each time; all three claims inside renewals' window (to 19:00)
    for n, (dial, end) in enumerate([((17, 30), (17, 31)), ((17, 50), (17, 51))], start=1):
        claim = _claim(conn, REN, now=ist(12, *dial))
        assert claim.request_id and claim.attempt_no == n
        _end(conn, claim.request_id, "failed", ended=ist(12, *end))
    claim = _claim(conn, REN, now=ist(12, 18, 10))
    assert claim.attempt_no == 3
    _end(conn, claim.request_id, "completed", "callback_requested", ended=ist(12, 18, 15),
         callback_at=ist(12, 18, 45))
    assert _lead(conn, REN)["state"] == "exhausted"
    assert _claim(conn, REN, now=ist(12, 18, 50)).blocked_by == Gate.FINAL


def test_dnd_blocks_the_shared_phone_lead_in_the_other_campaign(conn):
    rid = _claim(conn, REN).request_id
    applied = _end(conn, rid, "completed", "dnd")
    assert _lead(conn, REN)["state"] == "completed"           # the lead that said dnd
    assert _lead(conn, FB)["state"] == "dnd_blocked"          # the other lead on the phone
    assert applied.dnd_blocked == ((FB.campaign_id, FB.lead_id),)
    assert conn.execute("SELECT source FROM dnd_phones WHERE phone = ?", (SHARED,)).fetchone()[0] == rid


def test_dnd_leaves_a_lead_with_a_live_call_for_its_own_result(conn):
    """Defensive branch: under R3 a lead on a phone can't be live while another lead on
    the same phone gets a result, so set the state up directly. FB's live attempt is
    stored with a placeholder phone only to get past the one-live-call-per-phone index."""
    rid_ren = _claim(conn, REN).request_id
    rid_fb = make_request_id(FB.campaign_id, FB.lead_id, 1)
    conn.execute("INSERT INTO attempts (request_id, campaign_id, lead_id, attempt_no, tenant_id,"
                 " phone, status, dialed_at_sim) VALUES (?, ?, ?, 1, 'acme_insurance',"
                 " 'placeholder', 'active', ?)", (rid_fb, FB.campaign_id, FB.lead_id, to_db(NOW)))
    _end(conn, rid_ren, "completed", "dnd")
    assert _lead(conn, FB)["state"] == "pending"          # live: left for its own result
    _end(conn, rid_fb, "no_answer", ended=ist(12, 17, 40))
    assert _lead(conn, FB)["state"] == "dnd_blocked"      # precedence applied on_result


def test_unrecognised_result_is_stored_raw_and_completes_the_lead(conn):
    rid = _claim(conn, REN).request_id
    _end(conn, rid, "completed", "voicemail")
    assert _row(conn, rid)["disposition"] == "voicemail"
    assert _lead(conn, REN)["state"] == "completed"
    assert journal_counts(conn)["unrecognised_result"] == 1


def test_failure_mid_apply_rolls_back_attempt_lead_and_journal(conn, monkeypatch):
    rid = _claim(conn, REN).request_id
    import solution.store.writes as writes

    def boom(*a, **k):
        raise RuntimeError("crash between lead update and journal")
    monkeypatch.setattr(writes, "append_journal", boom)
    with pytest.raises(RuntimeError):
        _end(conn, rid, "busy")
    assert _row(conn, rid)["status"] == "dialing"
    assert _lead(conn, REN)["state"] == "pending"
    assert sum(journal_counts(conn).values()) == 0


def test_sweeper_source_journals_lost_webhook_recovered(conn):
    rid = _claim(conn, REN).request_id
    apply_result(conn, rid, CallResult("busy", None, NOW), "CA1", NOW, RULES, source="sweeper")
    assert journal_counts(conn)["lost_webhook_recovered"] == 1
    assert journal_counts(conn)["webhook_applied"] == 0
