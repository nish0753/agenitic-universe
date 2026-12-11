"""Every state change on the dial path. Each public function is ONE transaction.

    claim_attempt        gate check + insert/re-arm row as `dialing` + COMMIT  = THE FENCE
    record_post_outcome  what the POST told us (conditional on status='dialing')
    apply_result         a call ended: attempt, lead, DND fan-out, journal -- atomically

Resolving an ambiguous row (an orphaned `dialing`, or `unknown`) -- step 4. Every move is
conditional on the row still being ambiguous and is journalled `ambiguous_resolved`:

    resolve_adopt_active  lookup 200, call still running          -> active
    resolve_adopt_ended   lookup 200, call already ended          -> ended + result applied
    resolve_not_placed    404 trusted, or quiet period over       -> not_placed
    resolve_mark_unknown  orphaned `dialing` seen by the resolver -> unknown (journalled once)
    prepare_repost        404 + http_status NULL + repost gates pass -> `dialing` again with
                          the SAME request_id, committed before the re-POST (the fence again)

Status updates are conditional (`WHERE status ...`), so they only ever move forward:
a webhook that ended a call before its 201 was read is never undone by the 201.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime

from solution.domain.gates import Gate, first_blocking_gate, repost_blocking_gate
from solution.domain.models import FINAL_STATES, CallResult, LeadState, Rules
from solution.domain.transitions import Transition, on_phone_dnd, on_result
from solution.provider.outcomes import Accepted, NotPlaced, PlaceOutcome, Rejected, Unknown
from solution.store.db import transaction
from solution.store.queries import (
    LIVE_SQL, append_journal, attempts_used, build_lead_view, next_attempt_no,
)
from solution.store.times import from_db, to_db

AMBIGUOUS_SQL = "('dialing','unknown')"
_FINAL_SQL = "(" + ",".join(f"'{s.value}'" for s in FINAL_STATES) + ")"


def make_request_id(campaign_id: str, lead_id: str, attempt_no: int) -> str:
    """Derived, never random, never a try counter (the attempts CHECK enforces this)."""
    return f"{campaign_id}:{lead_id}:{attempt_no}"


# --------------------------------------------------------------------------- claim (the fence)
@dataclass(frozen=True)
class Claim:
    request_id: str | None          # set => a committed `dialing` row exists: safe to POST
    blocked_by: Gate | None = None  # set => nothing was written
    attempt_no: int | None = None
    phone: str | None = None


def claim_attempt(conn: sqlite3.Connection, campaign_id: str, lead_id: str,
                  rules: Rules, now: datetime) -> Claim:
    """Gate check and row write in ONE transaction: nothing can change between "the gate
    passed" and "the row exists". On return with a request_id the row is COMMITTED --
    only then may the caller send the POST (invariant 1)."""
    with transaction(conn):
        view = build_lead_view(conn, campaign_id, lead_id, rules)
        gate = first_blocking_gate(view, now, rules)
        if gate is not None:
            return Claim(None, gate)
        attempt_no = next_attempt_no(conn, campaign_id, lead_id)
        request_id = make_request_id(campaign_id, lead_id, attempt_no)
        phone = _lead_phone(conn, campaign_id, lead_id)
        tenant_id = rules.tenant_of(campaign_id).tenant_id
        rearmed = conn.execute(
            "UPDATE attempts SET status = 'dialing', dialed_at_sim = ?, http_status = NULL,"
            " tenant_id = ?, phone = ? WHERE request_id = ? AND status = 'not_placed'",
            (to_db(now), tenant_id, phone, request_id)).rowcount
        if not rearmed:
            conn.execute(
                "INSERT INTO attempts (request_id, campaign_id, lead_id, attempt_no, tenant_id,"
                " phone, status, dialed_at_sim) VALUES (?, ?, ?, ?, ?, ?, 'dialing', ?)",
                (request_id, campaign_id, lead_id, attempt_no, tenant_id, phone, to_db(now)))
    return Claim(request_id, None, attempt_no, phone)


# --------------------------------------------------------------------------- POST outcome
def record_post_outcome(conn: sqlite3.Connection, request_id: str, outcome: PlaceOutcome,
                        now: datetime, rules: Rules) -> bool:
    """Apply what POST /v1/calls returned. Returns True if the row moved.

    Only a `dialing` row moves: if a webhook already ended the call, nothing regresses.
    A violation-class rejection is journalled in the same transaction (invariant 9).
    """
    with transaction(conn):
        if isinstance(outcome, Accepted):
            moved = conn.execute(
                "UPDATE attempts SET status = 'active', call_sid = ?, http_status = ?"
                " WHERE request_id = ? AND status = 'dialing'",
                (outcome.call_sid, outcome.http_status, request_id)).rowcount
            # Webhook won the race: keep its `ended`, but still record what the 201 said.
            conn.execute(
                "UPDATE attempts SET call_sid = COALESCE(call_sid, ?),"
                " http_status = COALESCE(http_status, ?) WHERE request_id = ?",
                (outcome.call_sid, outcome.http_status, request_id))
            return moved == 1
        if isinstance(outcome, (NotPlaced, Rejected)):
            new_status, http_status = "not_placed", outcome.http_status
        elif isinstance(outcome, Unknown):
            new_status, http_status = "unknown", outcome.http_status
        else:  # pragma: no cover - exhaustive over PlaceOutcome
            raise TypeError(f"unexpected outcome {outcome!r}")
        moved = conn.execute(
            "UPDATE attempts SET status = ?, http_status = ? WHERE request_id = ? AND status = 'dialing'",
            (new_status, http_status, request_id)).rowcount == 1
        row = _attempt(conn, request_id)
        if moved and new_status == "not_placed":
            _settle_dnd_after_free(conn, row, rules)
        if isinstance(outcome, Rejected) and outcome.is_violation:
            append_journal(conn, now, "rejection", request_id=request_id,
                           campaign_id=row["campaign_id"], lead_id=row["lead_id"],
                           detail={"error": outcome.error, "detail": outcome.detail,
                                   "http_status": outcome.http_status})
        return moved


# --------------------------------------------------------------------------- result
@dataclass(frozen=True)
class Applied:
    outcome: str                                  # applied | duplicate | unknown_request
    campaign_id: str | None = None
    lead_id: str | None = None
    transition: Transition | None = None
    dnd_blocked: tuple[tuple[str, str], ...] = field(default_factory=tuple)  # fan-out


_SOURCE_KIND = {"webhook": "webhook_applied", "sweeper": "lost_webhook_recovered"}


def apply_result(conn: sqlite3.Connection, request_id: str, result: CallResult,
                 call_sid: str | None, now: datetime, rules: Rules,
                 source: str = "webhook") -> Applied:
    """A call ended. In ONE transaction: end the attempt (storing status and disposition
    exactly as received), move the lead per on_result, record DND and fan out, journal.
    Idempotent: a second delivery finds the attempt `ended` and only journals a duplicate.
    """
    with transaction(conn):
        return _apply_result(conn, request_id, result, call_sid, now, rules, source)


def _apply_result(conn: sqlite3.Connection, request_id: str, result: CallResult,
                  call_sid: str | None, now: datetime, rules: Rules, source: str) -> Applied:
    """apply_result's body; runs inside the caller's transaction."""
    kind = _SOURCE_KIND[source]
    # The lead's phone comes from `leads` (the authority), not the attempt's copy.
    attempt = conn.execute(
        "SELECT a.campaign_id, a.lead_id, a.status, l.phone FROM attempts a"
        " JOIN leads l ON l.campaign_id = a.campaign_id AND l.lead_id = a.lead_id"
        " WHERE a.request_id = ?", (request_id,)).fetchone()
    if attempt is None:
        append_journal(conn, now, "webhook_unknown_request", request_id=request_id,
                       detail={"call_sid": call_sid})
        return Applied("unknown_request")
    cid, lid, phone = attempt["campaign_id"], attempt["lead_id"], attempt["phone"]
    if attempt["status"] == "ended":
        append_journal(conn, now, "webhook_duplicate", request_id=request_id,
                       campaign_id=cid, lead_id=lid)
        return Applied("duplicate", cid, lid)

    conn.execute(
        "UPDATE attempts SET status = 'ended', call_sid = COALESCE(call_sid, ?),"
        " ended_at_sim = ?, result_status = ?, disposition = ?, callback_at_sim = ?"
        " WHERE request_id = ? AND status <> 'ended'",
        (call_sid, to_db(result.ended_at), result.status, result.disposition,
         to_db(result.callback_at), request_id))

    if result.disposition == rules.settings.dnd_disposition:
        conn.execute("INSERT INTO dnd_phones (phone, dnd_at_sim, source) VALUES (?, ?, ?)"
                     " ON CONFLICT (phone) DO NOTHING", (phone, to_db(result.ended_at), request_id))
    phone_is_dnd = _phone_is_dnd(conn, phone)

    transition = on_result(result, attempts_used(conn, cid, lid),
                           rules.campaign(cid).max_attempts, phone_is_dnd, rules)
    conn.execute("UPDATE leads SET state = ?, ready_at_sim = ? WHERE campaign_id = ? AND lead_id = ?",
                 (transition.state.value, to_db(transition.ready_at), cid, lid))

    # Whenever the phone is DND, not only when it just became DND: a lead skipped by an
    # earlier fan-out (it had a live call then) may be free now. Idempotent.
    blocked = _fan_out_dnd(conn, phone, (cid, lid), rules) if phone_is_dnd else ()

    if transition.anomaly:
        append_journal(conn, now, "unrecognised_result", request_id=request_id,
                       campaign_id=cid, lead_id=lid,
                       detail={"status": result.status, "disposition": result.disposition})
    append_journal(conn, now, kind, request_id=request_id, campaign_id=cid, lead_id=lid,
                   detail={"status": result.status, "disposition": result.disposition,
                           "lead_state": transition.state.value,
                           "dnd_blocked": [f"{c}:{l}" for c, l in blocked]})
    return Applied("applied", cid, lid, transition, blocked)


# --------------------------------------------------------------------------- DND
def fan_out_dnd(conn: sqlite3.Connection, phone: str, rules: Rules) -> tuple[tuple[str, str], ...]:
    """Public, own transaction: settle every lead on a DND phone (corrections use this)."""
    with transaction(conn):
        return _fan_out_dnd(conn, phone, None, rules)


def _fan_out_dnd(conn: sqlite3.Connection, phone: str, source_lead: tuple[str, str] | None,
                 rules: Rules) -> tuple[tuple[str, str], ...]:
    """R8: every lead on this phone (except `source_lead`, which on_result settles) that is
    not final and has no live call becomes dnd_blocked (or exhausted, by precedence).
    Idempotent: final leads are untouched. A lead with a live call is settled later -- by
    on_result if that call ends, or by _settle_dnd_after_free if it ends `not_placed`."""
    changed = []
    others = conn.execute("SELECT campaign_id, lead_id, state FROM leads WHERE phone = ?", (phone,))
    for row in others.fetchall():
        key = (row["campaign_id"], row["lead_id"])
        if key == source_lead:
            continue
        has_live = conn.execute(
            f"SELECT EXISTS (SELECT 1 FROM attempts WHERE campaign_id = ? AND lead_id = ?"
            f" AND status IN {LIVE_SQL})", key).fetchone()[0] == 1
        new_state = on_phone_dnd(LeadState(row["state"]), has_live, attempts_used(conn, *key),
                                 rules.campaign(key[0]).max_attempts)
        if new_state is not None:
            conn.execute("UPDATE leads SET state = ?, ready_at_sim = NULL"
                         " WHERE campaign_id = ? AND lead_id = ?", (new_state.value, *key))
            changed.append(key)
    return tuple(changed)


def _settle_dnd_after_free(conn: sqlite3.Connection, attempt: sqlite3.Row, rules: Rules) -> None:
    """A row just left the live set WITHOUT a result (not_placed). If its phone is DND, its
    lead was skipped by the fan-out and no on_result will ever come: settle it now, or it
    sits non-final behind the DND gate forever and the run never exits."""
    phone = _lead_phone(conn, attempt["campaign_id"], attempt["lead_id"])
    if _phone_is_dnd(conn, phone):
        _fan_out_dnd(conn, phone, None, rules)


# --------------------------------------------------------------------------- resolve (step 4)
@dataclass(frozen=True)
class Resolved:
    moved: bool                 # False => nothing written (row no longer ambiguous, or gated)
    outcome: str                # adopted_active | adopted_ended | not_placed | still_unknown | reposted
    blocked_by: Gate | None = None   # prepare_repost only: why it did NOT re-arm
    phone: str | None = None         # prepare_repost only: what to send


def _journal_resolved(conn, now, row, outcome: str, reason: str, **extra) -> None:
    append_journal(conn, now, "ambiguous_resolved", request_id=row["request_id"],
                   campaign_id=row["campaign_id"], lead_id=row["lead_id"],
                   detail={"outcome": outcome, "from": row["status"], "reason": reason, **extra})


ADOPTABLE_SQL = "('dialing','unknown','not_placed')"


def _ambiguous_row(conn: sqlite3.Connection, request_id: str,
                   include_not_placed: bool = False) -> sqlite3.Row | None:
    statuses = ADOPTABLE_SQL if include_not_placed else AMBIGUOUS_SQL
    return conn.execute(f"SELECT * FROM attempts WHERE request_id = ? AND status IN {statuses}",
                        (request_id,)).fetchone()


def resolve_adopt_active(conn: sqlite3.Connection, request_id: str, call_sid: str,
                         now: datetime, reason: str, include_not_placed: bool = False) -> Resolved:
    """Lookup 200 with the call still running: the provider placed it -> `active`.
    include_not_placed: corrections only -- the provider proves a `not_placed` row WAS placed."""
    with transaction(conn):
        row = _ambiguous_row(conn, request_id, include_not_placed)
        if row is None:
            return Resolved(False, "adopted_active")
        conn.execute("UPDATE attempts SET status = 'active', call_sid = COALESCE(call_sid, ?)"
                     " WHERE request_id = ?", (call_sid, request_id))
        _journal_resolved(conn, now, row, "adopted_active", reason, call_sid=call_sid)
    return Resolved(True, "adopted_active")


def resolve_adopt_ended(conn: sqlite3.Connection, request_id: str, result: CallResult,
                        call_sid: str | None, now: datetime, rules: Rules, reason: str,
                        include_not_placed: bool = False) -> Resolved:
    """Lookup 200 with the call already ended: adopt and apply its result, one transaction.
    The result arrived by lookup, not webhook -> also journalled lost_webhook_recovered;
    a webhook arriving later is a harmless duplicate."""
    with transaction(conn):
        row = _ambiguous_row(conn, request_id, include_not_placed)
        if row is None:
            return Resolved(False, "adopted_ended")
        _journal_resolved(conn, now, row, "adopted_ended", reason, call_sid=call_sid)
        _apply_result(conn, request_id, result, call_sid, now, rules, source="sweeper")
    return Resolved(True, "adopted_ended")


def resolve_not_placed(conn: sqlite3.Connection, request_id: str, now: datetime,
                       rules: Rules, reason: str) -> Resolved:
    """The call was never placed (trusted 404, or quiet period over) -> `not_placed`:
    slot, phone and attempt freed; the same request_id is re-armed by the next claim."""
    with transaction(conn):
        row = _ambiguous_row(conn, request_id)
        if row is None:
            return Resolved(False, "not_placed")
        conn.execute(f"UPDATE attempts SET status = 'not_placed'"
                     f" WHERE request_id = ? AND status IN {AMBIGUOUS_SQL}", (request_id,))
        _journal_resolved(conn, now, row, "not_placed", reason, http_status=row["http_status"])
        _settle_dnd_after_free(conn, row, rules)
    return Resolved(True, "not_placed")


def resolve_mark_unknown(conn: sqlite3.Connection, request_id: str, now: datetime,
                         reason: str) -> Resolved:
    """An orphaned `dialing` row (no POST in flight in this process) -> `unknown`.
    Journalled once here; later passes that still cannot decide write nothing."""
    with transaction(conn):
        row = conn.execute("SELECT * FROM attempts WHERE request_id = ? AND status = 'dialing'",
                           (request_id,)).fetchone()
        if row is None:
            return Resolved(False, "still_unknown")
        conn.execute("UPDATE attempts SET status = 'unknown' WHERE request_id = ? AND status = 'dialing'",
                     (request_id,))
        _journal_resolved(conn, now, row, "still_unknown", reason)
    return Resolved(True, "still_unknown")


def prepare_repost(conn: sqlite3.Connection, request_id: str, now: datetime,
                   rules: Rules, reason: str) -> Resolved:
    """Branch 3 (404, http_status NULL): re-arm the SAME request_id as `dialing` iff the
    repost gates pass, in one transaction -- the commit is the fence for the re-POST.
    Only FINAL / NOT_READY / WINDOW / DND apply (domain.gates.repost_blocking_gate): the
    row's own holds would make first_blocking_gate block it forever.
    `dialed_at_sim` restarts at now: the quiet period is measured from the latest send."""
    with transaction(conn):
        row = _ambiguous_row(conn, request_id)
        if row is None:
            return Resolved(False, "reposted")
        view = build_lead_view(conn, row["campaign_id"], row["lead_id"], rules)
        gate = repost_blocking_gate(view, now, rules)
        if gate is not None:
            return Resolved(False, "reposted", blocked_by=gate)
        conn.execute(f"UPDATE attempts SET status = 'dialing', dialed_at_sim = ?, http_status = NULL"
                     f" WHERE request_id = ? AND status IN {AMBIGUOUS_SQL}", (to_db(now), request_id))
        _journal_resolved(conn, now, row, "reposted", reason)
        phone = _lead_phone(conn, row["campaign_id"], row["lead_id"])
    return Resolved(True, "reposted", phone=phone)


# --------------------------------------------------------------------------- corrections (step 4)
def hold_lead(conn: sqlite3.Connection, campaign_id: str, lead_id: str, until: datetime) -> bool:
    """Push a non-final lead's ready_at to at least `until` (never earlier). Returns True if
    it changed. Only ever delays a dial, so it can never cause a violation."""
    with transaction(conn):
        row = conn.execute("SELECT state, ready_at_sim FROM leads WHERE campaign_id = ? AND lead_id = ?",
                           (campaign_id, lead_id)).fetchone()
        if row is None or LeadState(row["state"]) in FINAL_STATES:
            return False
        current = from_db(row["ready_at_sim"])
        if current is not None and current >= until:
            return False
        conn.execute("UPDATE leads SET ready_at_sim = ? WHERE campaign_id = ? AND lead_id = ?",
                     (to_db(until), campaign_id, lead_id))
        return True


def force_final(conn: sqlite3.Connection, campaign_id: str, lead_id: str, state: LeadState) -> bool:
    """The provider proved this lead must never be dialled again (dial_after_terminal /
    max_attempts_exceeded that no lookup explains). Non-final leads only; never downgrades."""
    assert state in FINAL_STATES
    with transaction(conn):
        return conn.execute(
            f"UPDATE leads SET state = ?, ready_at_sim = NULL WHERE campaign_id = ? AND lead_id = ?"
            f" AND state NOT IN {_FINAL_SQL}", (state.value, campaign_id, lead_id)).rowcount == 1


def record_dnd_phone(conn: sqlite3.Connection, phone: str, now: datetime, rules: Rules,
                     source: str = "provider_rejection") -> tuple[tuple[str, str], ...]:
    """dnd_violation: the provider knows this phone is DND. Record it and settle every lead
    on it, in one transaction."""
    with transaction(conn):
        conn.execute("INSERT INTO dnd_phones (phone, dnd_at_sim, source) VALUES (?, ?, ?)"
                     " ON CONFLICT (phone) DO NOTHING", (phone, to_db(now), source))
        return _fan_out_dnd(conn, phone, None, rules)


# --------------------------------------------------------------------------- helpers
def _attempt(conn: sqlite3.Connection, request_id: str) -> sqlite3.Row:
    return conn.execute("SELECT * FROM attempts WHERE request_id = ?", (request_id,)).fetchone()


def _lead_phone(conn: sqlite3.Connection, campaign_id: str, lead_id: str) -> str:
    return conn.execute("SELECT phone FROM leads WHERE campaign_id = ? AND lead_id = ?",
                        (campaign_id, lead_id)).fetchone()["phone"]


def _phone_is_dnd(conn: sqlite3.Connection, phone: str) -> bool:
    return conn.execute("SELECT EXISTS (SELECT 1 FROM dnd_phones WHERE phone = ?)",
                        (phone,)).fetchone()[0] == 1
