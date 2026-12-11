"""Step 4, module 1: resolve writes, the repost gate subset, and DND settling on free."""
from datetime import timedelta

import pytest

from solution.config import fixtures_hash, load_leads, load_rules
from solution.domain.gates import Gate, LeadView, first_blocking_gate, repost_blocking_gate
from solution.domain.models import CallResult, LeadState
from solution.provider.outcomes import NotPlaced, Unknown
from solution.store.db import connect
from solution.store.loader import load_fixtures
from solution.store.queries import attempts_used, build_lead_view, journal_counts
from solution.store.times import from_db, to_db
from solution.store.writes import (
    apply_result, claim_attempt, fan_out_dnd, prepare_repost, record_post_outcome,
    resolve_adopt_active, resolve_adopt_ended, resolve_mark_unknown, resolve_not_placed,
)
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


def status(conn, rid):
    return conn.execute("SELECT status FROM attempts WHERE request_id = ?", (rid,)).fetchone()[0]


def lead_state(conn, lead):
    return conn.execute("SELECT state FROM leads WHERE campaign_id = ? AND lead_id = ?",
                        (lead.campaign_id, lead.lead_id)).fetchone()[0]


def resolved_journal(conn):
    import json
    return [json.loads(r["detail"]) for r in conn.execute(
        "SELECT detail FROM journal WHERE kind = 'ambiguous_resolved' ORDER BY id")]


def unknown_row(conn, lead=REN, http_status=None, now=NOW):
    rid = claim_attempt(conn, lead.campaign_id, lead.lead_id, RULES, now).request_id
    record_post_outcome(conn, rid, Unknown(http_status, "timeout" if http_status is None else "504"), now, RULES)
    return rid


# ------------------------------------------------------------------ repost gate subset
def test_first_blocking_gate_would_block_a_repost_forever_but_repost_gate_does_not(conn):
    rid = unknown_row(conn)
    view = build_lead_view(conn, REN.campaign_id, REN.lead_id, RULES)
    assert first_blocking_gate(view, NOW, RULES) == Gate.LEAD_LIVE   # its own hold
    assert repost_blocking_gate(view, NOW, RULES) is None


def test_repost_gate_ignores_own_attempt_count_on_the_final_attempt():
    v = LeadView("c_acme_renewals", "x", LeadState.RETRY_WAIT, None, attempts_used=3,
                 lead_has_live_call=True, phone_is_dnd=False, phone_has_live_call=True,
                 tenant_inflight=4)
    assert first_blocking_gate(v, NOW, RULES) == Gate.ATTEMPTS
    assert repost_blocking_gate(v, NOW, RULES) is None


@pytest.mark.parametrize("change, gate", [
    (dict(state=LeadState.COMPLETED), Gate.FINAL),
    (dict(ready_at=NOW + timedelta(minutes=5)), Gate.NOT_READY),
    (dict(phone_is_dnd=True), Gate.DND),
])
def test_repost_gate_blocks_on_final_not_ready_dnd(change, gate):
    base = dict(campaign_id="c_acme_renewals", lead_id="x", state=LeadState.PENDING, ready_at=None,
                attempts_used=1, lead_has_live_call=True, phone_is_dnd=False,
                phone_has_live_call=True, tenant_inflight=4)
    assert repost_blocking_gate(LeadView(**(base | change)), NOW, RULES) == gate


def test_repost_gate_blocks_outside_window():
    v = LeadView("c_acme_renewals", "x", LeadState.PENDING, None, 1, True, False, True, 4)
    assert repost_blocking_gate(v, ist(12, 19, 30), RULES) == Gate.WINDOW


# ------------------------------------------------------------------ resolve writes
def test_adopt_active(conn):
    rid = unknown_row(conn, http_status=504)
    r = resolve_adopt_active(conn, rid, "CA9", NOW, "lookup_200_active")
    assert r.moved and status(conn, rid) == "active"
    assert conn.execute("SELECT call_sid FROM attempts WHERE request_id=?", (rid,)).fetchone()[0] == "CA9"
    assert resolved_journal(conn)[-1] == {"outcome": "adopted_active", "from": "unknown",
                                          "reason": "lookup_200_active", "call_sid": "CA9"}


def test_adopt_ended_applies_the_result_in_one_transaction(conn):
    rid = unknown_row(conn, http_status=504)
    res = CallResult("busy", None, NOW + timedelta(minutes=1), None)
    assert resolve_adopt_ended(conn, rid, res, "CA9", NOW, RULES, "lookup_200_ended").moved
    assert status(conn, rid) == "ended" and lead_state(conn, REN) == "retry_wait"
    j = journal_counts(conn)
    assert (j["ambiguous_resolved"], j["lost_webhook_recovered"]) == (1, 1)
    # the late webhook is a harmless duplicate
    assert apply_result(conn, rid, res, "CA9", NOW, RULES).outcome == "duplicate"


def test_not_placed_frees_slot_and_attempt_and_keeps_rid_reusable(conn):
    rid = unknown_row(conn, http_status=504)
    assert attempts_used(conn, REN.campaign_id, REN.lead_id) == 1
    assert resolve_not_placed(conn, rid, NOW, RULES, "lookup_404_trusted").moved
    assert status(conn, rid) == "not_placed"
    assert attempts_used(conn, REN.campaign_id, REN.lead_id) == 0
    assert claim_attempt(conn, REN.campaign_id, REN.lead_id, RULES, NOW).request_id == rid


def test_mark_unknown_only_moves_dialing_and_journals_once(conn):
    rid = claim_attempt(conn, REN.campaign_id, REN.lead_id, RULES, NOW).request_id
    assert resolve_mark_unknown(conn, rid, NOW, "orphaned_dialing").moved
    assert not resolve_mark_unknown(conn, rid, NOW, "orphaned_dialing").moved
    assert status(conn, rid) == "unknown" and len(resolved_journal(conn)) == 1


def test_prepare_repost_rearms_same_rid_as_dialing_and_restarts_quiet_clock(conn):
    rid = unknown_row(conn)
    later = NOW + timedelta(minutes=2)
    r = prepare_repost(conn, rid, later, RULES, "lookup_404_unparsed")
    assert r.moved and r.phone == SHARED
    row = conn.execute("SELECT * FROM attempts WHERE request_id=?", (rid,)).fetchone()
    assert (row["status"], row["http_status"], from_db(row["dialed_at_sim"])) == ("dialing", None, later)
    assert conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 1   # no new row, no new key


def test_prepare_repost_gated_writes_nothing(conn):
    rid = unknown_row(conn)
    before = journal_counts(conn)["ambiguous_resolved"]
    r = prepare_repost(conn, rid, ist(12, 19, 30), RULES, "lookup_404_unparsed")   # window shut
    assert (r.moved, r.blocked_by) == (False, Gate.WINDOW)
    assert status(conn, rid) == "unknown"
    assert journal_counts(conn)["ambiguous_resolved"] == before


@pytest.mark.parametrize("fn", ["active", "ended", "not_placed", "repost"])
def test_every_resolve_is_a_noop_once_the_row_is_no_longer_ambiguous(conn, fn):
    rid = unknown_row(conn, http_status=504)
    res = CallResult("busy", None, NOW + timedelta(minutes=1), None)
    apply_result(conn, rid, res, "CA1", NOW, RULES)          # webhook won the race
    before = journal_counts(conn)
    call = {"active": lambda: resolve_adopt_active(conn, rid, "CA1", NOW, "x"),
            "ended": lambda: resolve_adopt_ended(conn, rid, res, "CA1", NOW, RULES, "x"),
            "not_placed": lambda: resolve_not_placed(conn, rid, NOW, RULES, "x"),
            "repost": lambda: prepare_repost(conn, rid, NOW, RULES, "x")}[fn]
    assert not call().moved
    assert status(conn, rid) == "ended" and journal_counts(conn) == before


# ------------------------------------------------------------------ DND settling
def _dnd_on_shared_phone_while_fb_is_live(conn):
    """REN ends `dnd` while FB (same phone) holds a live row -- built via a placeholder
    phone on FB's attempt, since R3 rightly forbids two live calls to one phone."""
    rid_ren = claim_attempt(conn, REN.campaign_id, REN.lead_id, RULES, NOW).request_id
    conn.execute("INSERT INTO attempts (request_id, campaign_id, lead_id, attempt_no, tenant_id, phone,"
                 " status, http_status, dialed_at_sim) VALUES (?, ?, ?, 1, 'acme_insurance', 'placeholder',"
                 " 'unknown', NULL, ?)", (f"{FB.campaign_id}:{FB.lead_id}:1", FB.campaign_id, FB.lead_id,
                                         to_db(NOW)))
    apply_result(conn, rid_ren, CallResult("completed", "dnd", NOW + timedelta(minutes=2), None),
                 "CA1", NOW, RULES)
    assert lead_state(conn, FB) == "pending"      # skipped: it had a live row
    return f"{FB.campaign_id}:{FB.lead_id}:1"


def test_live_lead_on_dnd_phone_settled_when_resolver_marks_not_placed(conn):
    rid_fb = _dnd_on_shared_phone_while_fb_is_live(conn)
    resolve_not_placed(conn, rid_fb, NOW, RULES, "quiet_period_over")
    assert lead_state(conn, FB) == "dnd_blocked"


def test_live_lead_on_dnd_phone_settled_when_post_outcome_is_not_placed(conn):
    rid_fb = _dnd_on_shared_phone_while_fb_is_live(conn)
    conn.execute("UPDATE attempts SET status = 'dialing' WHERE request_id = ?", (rid_fb,))
    record_post_outcome(conn, rid_fb, NotPlaced(503), NOW, RULES)
    assert lead_state(conn, FB) == "dnd_blocked"


def test_apply_result_fans_out_on_an_already_dnd_phone(conn):
    """Old code fanned out only when the phone was NEWLY dnd. Here the phone became DND
    earlier (e.g. a dnd_violation correction), and the next result on it -- a plain
    `busy` -- must still settle the other free lead on that phone."""
    rid = claim_attempt(conn, REN.campaign_id, REN.lead_id, RULES, NOW).request_id
    conn.execute("INSERT INTO dnd_phones (phone, dnd_at_sim, source) VALUES (?, ?, 'provider_rejection')",
                 (SHARED, to_db(NOW)))
    applied = apply_result(conn, rid, CallResult("busy", None, NOW + timedelta(minutes=1), None),
                           "CA1", NOW, RULES)
    assert lead_state(conn, REN) == "dnd_blocked"                       # on_result, precedence
    assert applied.dnd_blocked == ((FB.campaign_id, FB.lead_id),)       # fan-out ran
    assert lead_state(conn, FB) == "dnd_blocked"


def test_public_fan_out_is_idempotent(conn):
    conn.execute("INSERT INTO dnd_phones (phone, dnd_at_sim, source) VALUES (?, ?, 'provider_rejection')",
                 (SHARED, to_db(NOW)))
    assert set(fan_out_dnd(conn, SHARED, RULES)) == {(REN.campaign_id, REN.lead_id), (FB.campaign_id, FB.lead_id)}
    assert fan_out_dnd(conn, SHARED, RULES) == ()
