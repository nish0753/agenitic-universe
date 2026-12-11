"""Step 4, module 2: every resolver branch, against a scripted provider (MockTransport)."""
import asyncio
import io
import json
from datetime import timedelta

import httpx
import pytest

from solution.config import fixtures_hash, load_leads, load_rules, load_webhook_secret
from solution.provider.client import ProviderClient
from solution.provider.outcomes import Unknown
from solution.runtime.context import Runtime
from solution.runtime.log import JsonLogger
from solution.runtime.resolver import LOOKUP_FAILED, WAITING, resolve_ambiguous, startup_recovery
from solution.store.db import connect
from solution.store.loader import load_fixtures
from solution.store.queries import journal_counts
from solution.store.writes import apply_result, claim_attempt, record_post_outcome
from solution.domain.models import CallResult
from solution.tests.conftest import ist

pytestmark = pytest.mark.anyio
RULES = load_rules()
REN = ("c_acme_renewals", "ren_0001")
RID = "c_acme_renewals:ren_0001:1"


class Provider:
    """lookups[rid] -> dict (200) | None (404) | int (that status); posts -> response factory."""

    def __init__(self):
        self.lookups, self.looked_up, self.posted = {}, [], []
        self.post_response = lambda body: httpx.Response(201, json={"call_sid": "CA-re"})

    def __call__(self, request):
        if request.method == "GET":
            rid = request.url.params["request_id"]
            self.looked_up.append(rid)
            v = self.lookups.get(rid)
            if v is None:
                return httpx.Response(404, json={"detail": {"error": "not_found"}})
            if isinstance(v, int):
                return httpx.Response(v, json={})
            return httpx.Response(200, json=v)
        body = json.loads(request.content)
        self.posted.append(body["request_id"])
        return self.post_response(body)


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def env(tmp_path):
    conn = connect(tmp_path / "d.sqlite")
    load_fixtures(conn, load_leads(), fixtures_hash())
    prov, clock, out = Provider(), Clock(ist(12, 17, 30)), io.StringIO()
    ctx = Runtime(conn=conn, rules=RULES, client=ProviderClient("http://p", transport=httpx.MockTransport(prov)),
                  log=JsonLogger(out, sim_now=clock), sim_now=clock, webhook_secret=load_webhook_secret(),
                  callback_url="http://cb", speed=600.0)
    yield ctx, prov, clock
    conn.close()


def make_ambiguous(ctx, http_status, lead=REN):
    rid = claim_attempt(ctx.conn, *lead, RULES, ctx.sim_now()).request_id
    record_post_outcome(ctx.conn, rid, Unknown(http_status, "x"), ctx.sim_now(), RULES)
    return rid


def status(ctx, rid=RID):
    return ctx.conn.execute("SELECT status, http_status FROM attempts WHERE request_id=?", (rid,)).fetchone()


async def drain(ctx):
    while ctx.tasks:
        await asyncio.gather(*list(ctx.tasks), return_exceptions=True)
        await asyncio.sleep(0)


ENDED = {"call_sid": "CA1", "request_id": RID, "state": "ended", "result": {
    "status": "busy", "disposition": None, "callback_at": None,
    "ended_at": "2026-11-12T17:31:00+05:30"}}


async def test_branch1_lookup_200_active_is_adopted(env):
    ctx, prov, _ = env
    make_ambiguous(ctx, 504)
    prov.lookups[RID] = {"call_sid": "CA1", "request_id": RID, "state": "active"}
    assert await resolve_ambiguous(ctx) == {"adopted_active": 1}
    assert tuple(status(ctx)) == ("active", 504)


async def test_branch1_lookup_200_ended_is_adopted_and_applied(env):
    ctx, prov, _ = env
    make_ambiguous(ctx, None)
    prov.lookups[RID] = ENDED
    assert await resolve_ambiguous(ctx) == {"adopted_ended": 1}
    assert status(ctx)["status"] == "ended"
    assert ctx.conn.execute("SELECT state FROM leads WHERE lead_id='ren_0001'").fetchone()[0] == "retry_wait"
    assert journal_counts(ctx.conn)["lost_webhook_recovered"] == 1


async def test_branch2_404_with_http_status_is_trusted(env):
    ctx, prov, _ = env
    make_ambiguous(ctx, 504)                       # pre-create 504: handler returned
    assert await resolve_ambiguous(ctx) == {"not_placed": 1}
    assert status(ctx)["status"] == "not_placed"
    assert prov.posted == []                       # nothing re-sent


async def test_branch3_404_null_gates_pass_reposts_the_same_request_id(env):
    ctx, prov, _ = env
    make_ambiguous(ctx, None)                      # our timeout: never parsed
    assert await resolve_ambiguous(ctx) == {"reposted": 1}
    assert RID in ctx.inflight
    await drain(ctx)
    assert prov.posted == [RID]                    # same key, exactly once
    assert tuple(status(ctx)) == ("active", 201) and not ctx.inflight
    assert ctx.conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 1


async def test_branch3_repost_answered_504_then_trusted_404_next_pass(env):
    ctx, prov, _ = env
    make_ambiguous(ctx, None)
    prov.post_response = lambda body: httpx.Response(504, json={"error": "upstream_timeout"})
    await resolve_ambiguous(ctx)
    await drain(ctx)
    assert tuple(status(ctx)) == ("unknown", 504)
    assert await resolve_ambiguous(ctx) == {"not_placed": 1}


async def test_branch4_gates_fail_waits_out_the_quiet_period_then_not_placed(env):
    ctx, prov, clock = env
    clock.t = ist(12, 18, 58)                      # renewals closes 19:00
    make_ambiguous(ctx, None)
    clock.t = ist(12, 19, 0, 30)                   # window shut; 150 sim s = 0.25 real s
    assert await resolve_ambiguous(ctx) == {WAITING: 1}
    assert status(ctx)["status"] == "unknown" and prov.posted == []
    clock.t = ist(12, 18, 58) + timedelta(seconds=3 * 600 + 1)   # just over 3 real s
    assert await resolve_ambiguous(ctx) == {"not_placed": 1}
    detail = json.loads(ctx.conn.execute("SELECT detail FROM journal WHERE kind='ambiguous_resolved'"
                                         " ORDER BY id DESC").fetchone()[0])
    assert detail["reason"] == "quiet_period_over:window"
    assert prov.posted == []


async def test_in_flight_dialing_rows_are_skipped(env):
    ctx, prov, _ = env
    rid = claim_attempt(ctx.conn, *REN, RULES, ctx.sim_now()).request_id
    ctx.inflight.add(rid)
    assert await resolve_ambiguous(ctx) == {}
    assert prov.looked_up == [] and status(ctx)["status"] == "dialing"


async def test_startup_recovery_resolves_orphan_and_journals_pass(env):
    ctx, prov, _ = env
    rid = make_ambiguous(ctx, 504)
    prov.lookups[rid] = {"call_sid": "CA1", "request_id": rid, "state": "active"}

    assert await startup_recovery(ctx) == {"adopted_active": 1}
    assert status(ctx, rid)["status"] == "active"
    row = ctx.conn.execute(
        "SELECT detail FROM journal WHERE kind='recovery_pass'"
    ).fetchone()
    assert row is not None
    detail = json.loads(row["detail"])
    assert detail["rows_found"]["unknown"] == 1
    assert detail["outcomes"]["adopted_active"] == 1


async def test_orphaned_dialing_is_marked_unknown_then_resolved(env):
    ctx, prov, _ = env
    claim_attempt(ctx.conn, *REN, RULES, ctx.sim_now())   # dialing, nobody waiting on it
    prov.lookups[RID] = {"call_sid": "CA1", "request_id": RID, "state": "active"}
    assert await resolve_ambiguous(ctx) == {"adopted_active": 1}
    outcomes = [json.loads(r[0])["outcome"] for r in ctx.conn.execute(
        "SELECT detail FROM journal WHERE kind='ambiguous_resolved' ORDER BY id")]
    assert outcomes == ["still_unknown", "adopted_active"]


async def test_lookup_error_decides_nothing(env):
    ctx, prov, _ = env
    make_ambiguous(ctx, None)
    prov.lookups[RID] = 500
    assert await resolve_ambiguous(ctx) == {LOOKUP_FAILED: 1}
    assert status(ctx)["status"] == "unknown" and prov.posted == []


async def test_webhook_winning_the_race_makes_resolution_a_noop(env):
    ctx, prov, _ = env
    make_ambiguous(ctx, 504)
    original = prov.__call__

    def lookup_then_webhook(request):
        apply_result(ctx.conn, RID, CallResult("busy", None, ist(12, 17, 31), None), "CA1",
                     ctx.sim_now(), RULES)          # arrives while our lookup is in the air
        return original(request)
    ctx.client = ProviderClient("http://p", transport=httpx.MockTransport(lookup_then_webhook))
    assert await resolve_ambiguous(ctx) == {"noop_not_placed": 1}
    assert status(ctx)["status"] == "ended"


# ------------------------------------------------------------------ sweeper (module 3)
from solution.provider.outcomes import Accepted  # noqa: E402
from solution.runtime.resolver import (  # noqa: E402
    ALREADY_ENDED, NOT_FOUND, RECOVERED, STILL_ACTIVE, sweep_active,
)


def make_active(ctx, lead=REN):
    rid = claim_attempt(ctx.conn, *lead, RULES, ctx.sim_now()).request_id
    record_post_outcome(ctx.conn, rid, Accepted("CA1", 201), ctx.sim_now(), RULES)
    return rid


async def test_sweeper_ignores_young_active_rows(env):
    ctx, prov, clock = env
    make_active(ctx)
    clock.t += timedelta(minutes=7, seconds=59)
    assert await sweep_active(ctx) == {}
    assert prov.looked_up == []


async def test_sweeper_recovers_a_lost_webhook(env):
    ctx, prov, clock = env
    make_active(ctx)
    prov.lookups[RID] = ENDED
    clock.t += timedelta(minutes=8)
    assert await sweep_active(ctx) == {RECOVERED: 1}
    assert status(ctx)["status"] == "ended"
    assert ctx.conn.execute("SELECT state FROM leads WHERE lead_id='ren_0001'").fetchone()[0] == "retry_wait"
    j = journal_counts(ctx.conn)
    assert (j["lost_webhook_recovered"], j["webhook_applied"]) == (1, 0)
    # the webhook turning up late is a duplicate, not a second application
    assert apply_result(ctx.conn, RID, CallResult("busy", None, ist(12, 17, 31), None), "CA1",
                        ctx.sim_now(), RULES).outcome == "duplicate"


async def test_sweeper_leaves_a_still_running_call_alone(env):
    ctx, prov, clock = env
    make_active(ctx)
    prov.lookups[RID] = {"call_sid": "CA1", "request_id": RID, "state": "active"}
    clock.t += timedelta(minutes=9)
    assert await sweep_active(ctx) == {STILL_ACTIVE: 1}
    assert status(ctx)["status"] == "active"


async def test_sweeper_not_found_and_lookup_error_change_nothing(env):
    ctx, prov, clock = env
    make_active(ctx)
    clock.t += timedelta(minutes=9)
    assert await sweep_active(ctx) == {NOT_FOUND: 1}
    prov.lookups[RID] = 503
    assert await sweep_active(ctx) == {LOOKUP_FAILED: 1}
    assert status(ctx)["status"] == "active"


async def test_sweeper_loses_the_race_to_the_webhook_gracefully(env):
    ctx, prov, clock = env
    make_active(ctx)
    clock.t += timedelta(minutes=9)
    original = prov.__call__

    def lookup_then_webhook(request):
        apply_result(ctx.conn, RID, CallResult("busy", None, ist(12, 17, 31), None), "CA1",
                     ctx.sim_now(), RULES)
        prov.lookups[RID] = ENDED
        return original(request)
    ctx.client = ProviderClient("http://p", transport=httpx.MockTransport(lookup_then_webhook))
    assert await sweep_active(ctx) == {ALREADY_ENDED: 1}
    assert journal_counts(ctx.conn)["lost_webhook_recovered"] == 0
