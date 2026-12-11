"""claim_and_dial + post_and_record against a fake provider (httpx.MockTransport)."""
import asyncio
import io
import json

import httpx
import pytest

from solution.config import fixtures_hash, load_leads, load_rules, load_webhook_secret
from solution.provider.client import ProviderClient
from solution.runtime.context import EXIT_FATAL, EXIT_STRICT, Runtime
from solution.runtime.dispatcher import claim_and_dial, is_done
from solution.runtime.log import JsonLogger
from solution.store.db import connect
from solution.store.loader import load_fixtures
from solution.store.queries import journal_counts, tenant_inflight_counts
from solution.store.times import to_db
from solution.tests.conftest import ist

pytestmark = pytest.mark.anyio
RULES = load_rules()
LEADS = load_leads()


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def make_ctx(tmp_path, handler, now=ist(12, 17, 30), strict=False):
    conn = connect(tmp_path / "d.sqlite")
    load_fixtures(conn, LEADS, fixtures_hash())
    clock = Clock(now)
    out = io.StringIO()
    ctx = Runtime(conn=conn, rules=RULES,
                  client=ProviderClient("http://p", transport=httpx.MockTransport(handler)),
                  log=JsonLogger(out, sim_now=clock), sim_now=clock,
                  webhook_secret=load_webhook_secret(), callback_url="http://cb", strict=strict)
    ctx.out, ctx.clock = out, clock
    return ctx


def accept_all(request):
    body = json.loads(request.content)
    return httpx.Response(201, json={"call_sid": "CA-" + body["request_id"]})


async def drain(ctx):
    while ctx.tasks:
        await asyncio.gather(*list(ctx.tasks), return_exceptions=True)


def statuses(ctx):
    return dict(ctx.conn.execute("SELECT status, COUNT(*) FROM attempts GROUP BY status").fetchall())


async def test_first_pass_fills_every_tenant_to_its_limit(tmp_path):
    ctx = make_ctx(tmp_path, accept_all)
    assert await claim_and_dial(ctx) == 7          # acme 4 + zen 3
    await drain(ctx)
    assert statuses(ctx) == {"active": 7}
    assert tenant_inflight_counts(ctx.conn) == {"acme_insurance": 4, "zen_retail": 3}
    assert await claim_and_dial(ctx) == 0          # full: nothing more


async def test_nothing_claimed_when_every_window_is_closed(tmp_path):
    ctx = make_ctx(tmp_path, accept_all, now=ist(12, 21, 0))
    assert await claim_and_dial(ctx) == 0


async def test_row_is_committed_before_the_post_is_sent(tmp_path):
    """Invariant 1: inside the provider handler, our row must already be visible."""
    seen = []

    def handler(request):
        rid = json.loads(request.content)["request_id"]
        seen.append(ctx.conn.execute("SELECT status FROM attempts WHERE request_id = ?", (rid,)).fetchone()[0])
        return accept_all(request)
    ctx = make_ctx(tmp_path, handler)
    await claim_and_dial(ctx)
    await drain(ctx)
    assert seen and set(seen) == {"dialing"}


async def test_due_callback_is_claimed_before_fresh_leads(tmp_path):
    ctx = make_ctx(tmp_path, accept_all)
    ctx.conn.execute("UPDATE leads SET state = 'callback_wait', ready_at_sim = ? WHERE lead_id = 'ren_0070'",
                     (to_db(ist(12, 17, 0)),))
    await claim_and_dial(ctx)
    first = [json.loads(l) for l in ctx.out.getvalue().splitlines() if '"attempt_claimed"' in l][0]
    assert first["lead_id"] == "ren_0070"


async def test_503_is_not_placed_then_rearmed_with_the_same_request_id(tmp_path):
    calls = []

    def handler(request):
        calls.append(json.loads(request.content)["request_id"])
        return httpx.Response(503, json={"error": "service_unavailable"}) if len(calls) == 1 else accept_all(request)
    ctx = make_ctx(tmp_path, handler)
    ctx.conn.execute("UPDATE leads SET state = 'completed' WHERE lead_id <> 'ren_0001'")
    await claim_and_dial(ctx); await drain(ctx)
    assert statuses(ctx) == {"not_placed": 1}
    await claim_and_dial(ctx); await drain(ctx)
    assert calls == ["c_acme_renewals:ren_0001:1"] * 2
    assert statuses(ctx) == {"active": 1}


async def test_violation_rejection_continues_in_normal_mode(tmp_path):
    def handler(request):
        return httpx.Response(422, json={"error": "retry_too_early", "detail": "earliest=x"})
    ctx = make_ctx(tmp_path, handler)
    await claim_and_dial(ctx); await drain(ctx)
    assert not ctx.stop.is_set()
    assert journal_counts(ctx.conn)["rejection"] == 7
    assert statuses(ctx) == {"not_placed": 7}


async def test_violation_rejection_aborts_under_strict_with_a_state_dump(tmp_path):
    def handler(request):
        return httpx.Response(429, json={"error": "tenant_concurrency_exceeded", "detail": "active=4 max=4"})
    ctx = make_ctx(tmp_path, handler, strict=True)
    await claim_and_dial(ctx); await drain(ctx)
    assert ctx.stop.is_set() and ctx.exit_code == EXIT_STRICT
    abort = [json.loads(l) for l in ctx.out.getvalue().splitlines() if '"abort"' in l][0]
    assert {"lead", "attempts", "view", "tenant_inflight"} <= set(abort["state"])


async def test_unknown_lead_aborts_even_without_strict(tmp_path):
    def handler(request):
        return httpx.Response(422, json={"detail": {"error": "unknown_lead"}})
    ctx = make_ctx(tmp_path, handler)
    await claim_and_dial(ctx); await drain(ctx)
    assert ctx.stop.is_set() and ctx.exit_code == EXIT_FATAL
    assert journal_counts(ctx.conn)["rejection"] == 0


async def test_timeout_leaves_the_row_unknown_holding_its_slot(tmp_path):
    def handler(request):
        raise httpx.ReadTimeout("slow")
    ctx = make_ctx(tmp_path, handler)
    await claim_and_dial(ctx); await drain(ctx)
    assert statuses(ctx) == {"unknown": 7}
    assert await claim_and_dial(ctx) == 0  # slots still held: pessimistic


async def test_is_done_requires_final_leads_and_no_live_attempts(tmp_path):
    ctx = make_ctx(tmp_path, accept_all)
    assert not is_done(ctx.conn)
    ctx.conn.execute("UPDATE leads SET state = 'completed'")
    assert is_done(ctx.conn)
    ctx.conn.execute("INSERT INTO attempts (request_id, campaign_id, lead_id, attempt_no, tenant_id, phone,"
                     " status, dialed_at_sim) VALUES ('c_acme_renewals:ren_0001:1', 'c_acme_renewals',"
                     " 'ren_0001', 1, 'acme_insurance', 'p', 'unknown', ?)", (to_db(ist(12, 17, 30)),))
    assert not is_done(ctx.conn)  # a final lead with a live row still blocks exit
