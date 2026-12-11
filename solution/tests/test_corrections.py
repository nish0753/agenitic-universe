"""Step 4, module 4: per-kind rejection corrections. Every test ends with the ruling-2
check: the NEXT claim pass sends nothing that would repeat the violation."""
import asyncio
import io
import json
from datetime import timedelta

import httpx
import pytest

from solution.config import fixtures_hash, load_leads, load_rules, load_webhook_secret
from solution.domain.windows import effective_open
from solution.provider.client import ProviderClient
from solution.runtime.context import Runtime
from solution.runtime.corrections import parse_call_sid, parse_int, parse_time
from solution.runtime.dispatcher import claim_and_dial
from solution.runtime.log import JsonLogger
from solution.store.db import connect
from solution.store.loader import load_fixtures
from solution.store.queries import journal_counts
from solution.store.times import from_db, to_db
from solution.tests.conftest import ist

pytestmark = pytest.mark.anyio
RULES = load_rules()
LEADS = load_leads()
NOW = ist(12, 17, 30)
_by = lambda cid: {l.phone: l for l in LEADS if l.campaign_id == cid}
SHARED = sorted(_by("c_acme_renewals").keys() & _by("c_acme_feedback").keys())[0]
REN, FB = _by("c_acme_renewals")[SHARED], _by("c_acme_feedback")[SHARED]
REN_RID = f"{REN.campaign_id}:{REN.lead_id}:1"


class Provider:
    """Rejects the POSTs in `reject` (rid -> (status, body)) once each; accepts the rest."""

    def __init__(self):
        self.reject, self.posted, self.calls, self.lookups = {}, [], {}, {}

    def __call__(self, request):
        if request.method == "GET" and request.url.path.startswith("/v1/calls/"):
            v = self.calls.get(request.url.path.rsplit("/", 1)[1])
            return httpx.Response(200, json=v) if v else httpx.Response(404, json={})
        if request.method == "GET":
            v = self.lookups.get(request.url.params["request_id"])
            return httpx.Response(200, json=v) if v else httpx.Response(404, json={})
        rid = json.loads(request.content)["request_id"]
        self.posted.append(rid)
        if rid in self.reject:
            status, body = self.reject.pop(rid)
            return httpx.Response(status, json=body)
        return httpx.Response(201, json={"call_sid": "CA-" + rid})


@pytest.fixture
def env(tmp_path):
    conn = connect(tmp_path / "d.sqlite")
    load_fixtures(conn, LEADS, fixtures_hash())
    prov, out = Provider(), io.StringIO()
    ctx = Runtime(conn=conn, rules=RULES, client=ProviderClient("http://p", transport=httpx.MockTransport(prov)),
                  log=JsonLogger(out, sim_now=lambda: NOW), sim_now=lambda: NOW,
                  webhook_secret=load_webhook_secret(), callback_url="http://cb")
    ctx.out = out
    yield ctx, prov
    conn.close()


def only(ctx, *leads):
    """Every other lead final, so a pass can only claim `leads`."""
    keep = {(l.campaign_id, l.lead_id) for l in leads}
    for l in LEADS:
        if (l.campaign_id, l.lead_id) not in keep:
            ctx.conn.execute("UPDATE leads SET state='completed' WHERE campaign_id=? AND lead_id=?",
                             (l.campaign_id, l.lead_id))


async def tick(ctx):
    n = await claim_and_dial(ctx)
    while ctx.tasks:
        await asyncio.gather(*list(ctx.tasks), return_exceptions=True)
        await asyncio.sleep(0)
    return n


def lead(ctx, l):
    return ctx.conn.execute("SELECT state, ready_at_sim FROM leads WHERE campaign_id=? AND lead_id=?",
                            (l.campaign_id, l.lead_id)).fetchone()


async def rejected_once_then_quiet(ctx, prov, status, body, *leads):
    only(ctx, *(leads or (REN,)))
    prov.reject[REN_RID] = (status, body)
    await tick(ctx)
    assert REN_RID in prov.posted and journal_counts(ctx.conn)["rejection"] == 1
    sent = len(prov.posted)
    await tick(ctx)                                     # ruling 2
    assert len(prov.posted) == sent, prov.posted[sent:]


# ------------------------------------------------------------------ parsing
def test_parsers_read_the_servers_detail_formats():
    d = "last=busy at 2026-11-12T17:00:00+05:30, earliest=2026-11-12T18:00:00+05:30"
    assert parse_time(d, "earliest") == ist(12, 18, 0)
    assert parse_time("sim_now=2026-11-12T19:00:30.123456+05:30", "sim_now") == ist(12, 19, 0, 30) + timedelta(microseconds=123456)
    assert parse_int("active=4 max=4", "active") == 4
    assert parse_call_sid("active call CAabc123") == "CAabc123"
    assert parse_time("garbage", "earliest") is None and parse_time(None, "x") is None


# ------------------------------------------------------------------ local corrections
async def test_retry_too_early_sets_ready_at_to_their_earliest(env):
    ctx, prov = env
    earliest = NOW + timedelta(minutes=50)
    await rejected_once_then_quiet(ctx, prov, 422, {"error": "retry_too_early",
                                   "detail": f"last=busy at {NOW.isoformat()}, earliest={earliest.isoformat()}"})
    assert from_db(lead(ctx, REN)["ready_at_sim"]) == earliest


async def test_callback_too_early_waits_for_the_window_opening_after_callback_at(env):
    ctx, prov = env
    cb = ist(12, 18, 59, 30)                           # renewals closes 19:00 -> next day 10:00
    await rejected_once_then_quiet(ctx, prov, 422, {"error": "callback_too_early",
                                   "detail": f"callback_at={cb.isoformat()}"})
    assert from_db(lead(ctx, REN)["ready_at_sim"]) == effective_open(cb, RULES.campaign(REN.campaign_id), RULES)


async def test_outside_window_uses_their_clock(env):
    ctx, prov = env
    theirs = ist(12, 19, 0, 30)                        # they are 90 sim min ahead of us
    await rejected_once_then_quiet(ctx, prov, 422, {"error": "outside_calling_window",
                                   "detail": f"sim_now={theirs.isoformat()}"})
    assert from_db(lead(ctx, REN)["ready_at_sim"]) == ist(13, 10, 0)
    line = next(json.loads(l) for l in ctx.out.getvalue().splitlines() if '"provider_rejection"' in l)
    assert line["correction_data"]["clock_gap_sim_s"] == -5430.0


async def test_outside_window_disagreement_falls_back_to_a_hold(env):
    ctx, prov = env
    await rejected_once_then_quiet(ctx, prov, 422, {"error": "outside_calling_window",
                                   "detail": f"sim_now={NOW.isoformat()}"})   # we think it's open
    assert from_db(lead(ctx, REN)["ready_at_sim"]) == NOW + timedelta(minutes=15)


async def test_unparseable_detail_falls_back_to_a_hold_never_to_no_change(env):
    ctx, prov = env
    await rejected_once_then_quiet(ctx, prov, 422, {"error": "retry_too_early", "detail": "???"})
    assert from_db(lead(ctx, REN)["ready_at_sim"]) == NOW + timedelta(minutes=15)


async def test_tenant_concurrency_holds_the_whole_tenant(env):
    ctx, prov = env
    # REN must be among the first 4 claimed: pick renewals leads that sort after it
    others = sorted((l for l in LEADS if l.campaign_id == "c_acme_renewals" and l.lead_id > REN.lead_id),
                    key=lambda l: l.lead_id)[:5]
    only(ctx, REN, *others)
    prov.reject[REN_RID] = (429, {"error": "tenant_concurrency_exceeded", "detail": "active=4 max=4"})
    await tick(ctx)
    assert ctx.tenant_hold_until["acme_insurance"] == NOW + timedelta(minutes=15)
    sent = len(prov.posted)
    await tick(ctx)                                     # 3 acme live, 1 slot "free": still nothing
    assert len(prov.posted) == sent


async def test_dnd_violation_records_the_phone_and_blocks_every_lead_on_it(env):
    ctx, prov = env
    ctx.conn.execute("UPDATE leads SET ready_at_sim=? WHERE campaign_id=? AND lead_id=?",   # REN goes first
                     (to_db(NOW + timedelta(hours=1)), FB.campaign_id, FB.lead_id))
    await rejected_once_then_quiet(ctx, prov, 422, {"error": "dnd_violation",
                                   "detail": "phone opted out (dnd) earlier"}, REN, FB)
    assert lead(ctx, REN)["state"] == lead(ctx, FB)["state"] == "dnd_blocked"
    assert ctx.conn.execute("SELECT source FROM dnd_phones WHERE phone=?", (SHARED,)).fetchone()[0] \
        == "provider_rejection"


# ------------------------------------------------------------------ lookup corrections
async def test_concurrent_dial_finds_and_adopts_the_holder(env):
    """FB's row is `not_placed` (we trusted a 404) but the provider has it live."""
    ctx, prov = env
    fb_rid = f"{FB.campaign_id}:{FB.lead_id}:1"
    ctx.conn.execute("INSERT INTO attempts (request_id, campaign_id, lead_id, attempt_no, tenant_id, phone,"
                     " status, http_status, dialed_at_sim) VALUES (?, ?, ?, 1, 'acme_insurance', ?,"
                     " 'not_placed', 504, ?)", (fb_rid, FB.campaign_id, FB.lead_id, SHARED, to_db(NOW)))
    ctx.conn.execute("UPDATE leads SET ready_at_sim=? WHERE campaign_id=? AND lead_id=?",
                     (to_db(NOW + timedelta(hours=1)), FB.campaign_id, FB.lead_id))
    prov.calls["CA77"] = {"call_sid": "CA77", "request_id": fb_rid, "state": "active"}
    await rejected_once_then_quiet(ctx, prov, 409, {"error": "concurrent_dial_same_phone",
                                   "detail": "active call CA77"}, REN, FB)
    assert ctx.conn.execute("SELECT status, call_sid FROM attempts WHERE request_id=?",
                            (fb_rid,)).fetchone()[:] == ("active", "CA77")


async def test_dial_after_terminal_unexplained_forces_completed(env):
    ctx, prov = env
    await rejected_once_then_quiet(ctx, prov, 422, {"error": "dial_after_terminal",
                                   "detail": "lead already interested"})
    assert lead(ctx, REN)["state"] == "completed"


async def test_dial_after_terminal_explained_by_lookup_adopts_the_real_result(env):
    ctx, prov = env
    prov.lookups[REN_RID] = {"call_sid": "CA1", "request_id": REN_RID, "state": "ended", "result": {
        "status": "completed", "disposition": "interested", "callback_at": None,
        "ended_at": "2026-11-12T17:20:00+05:30"}}
    await rejected_once_then_quiet(ctx, prov, 422, {"error": "dial_after_terminal",
                                   "detail": "lead already interested"})
    row = ctx.conn.execute("SELECT status, disposition FROM attempts WHERE request_id=?", (REN_RID,)).fetchone()
    assert tuple(row) == ("ended", "interested") and lead(ctx, REN)["state"] == "completed"


async def test_max_attempts_unexplained_forces_exhausted(env):
    ctx, prov = env
    await rejected_once_then_quiet(ctx, prov, 422, {"error": "max_attempts_exceeded", "detail": "attempts=3"})
    assert lead(ctx, REN)["state"] == "exhausted"
