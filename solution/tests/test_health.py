"""Step 4, module 5: mid-run provider check and the stuck-live-row report."""
import io
import json
from datetime import timedelta

import httpx
import pytest

from solution.config import fixtures_hash, load_leads, load_rules, load_webhook_secret
from solution.provider.client import ProviderClient
from solution.runtime.context import EXIT_FATAL, Runtime
from solution.runtime.health import ProviderMonitor, report_stuck
from solution.runtime.log import JsonLogger
from solution.store.db import connect
from solution.store.loader import load_fixtures
from solution.store.writes import claim_attempt
from solution.tests.conftest import ist

pytestmark = pytest.mark.anyio
RULES = load_rules()


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def ctx_with(tmp_path, handler, clock=None):
    conn = connect(tmp_path / "d.sqlite")
    load_fixtures(conn, load_leads(), fixtures_hash())
    clock = clock or Clock(ist(12, 17, 30))
    out = io.StringIO()
    ctx = Runtime(conn=conn, rules=RULES, client=ProviderClient("http://p", transport=httpx.MockTransport(handler)),
                  log=JsonLogger(out, sim_now=clock), sim_now=clock, webhook_secret=load_webhook_secret(),
                  callback_url="http://cb", speed=600.0)
    ctx.out, ctx.clock = out, clock
    return ctx


def clock_body(epoch):
    return httpx.Response(200, json={"sim_now": "2026-11-12T17:30:00+05:30", "speed": 600.0,
                                     "sim_epoch": "2026-11-12T17:30:00+05:30", "real_epoch": epoch})


async def test_monitor_is_throttled_and_quiet_while_the_run_id_matches(tmp_path):
    calls = []
    ctx = ctx_with(tmp_path, lambda r: calls.append(1) or clock_body(1.5))
    t = Clock(0.0)
    mon = ProviderMonitor(repr(1.5), every_real_s=10, real_now=t)
    assert not await mon.check(ctx)            # not due yet
    t.t = 10.0
    assert await mon.check(ctx) and calls == [1]
    t.t = 15.0
    assert not await mon.check(ctx)
    assert not ctx.stop.is_set()


async def test_monitor_aborts_when_the_provider_restarted(tmp_path):
    ctx = ctx_with(tmp_path, lambda r: clock_body(2.0))
    t = Clock(0.0)
    mon = ProviderMonitor(repr(1.5), every_real_s=10, real_now=t)
    t.t = 10.0
    await mon.check(ctx)
    assert ctx.stop.is_set() and ctx.exit_code == EXIT_FATAL
    line = [json.loads(l) for l in ctx.out.getvalue().splitlines() if '"abort"' in l][0]
    assert line["reason"] == "provider_restarted"


async def test_monitor_tolerates_blips_then_gives_up(tmp_path):
    state = {"up": False}

    def handler(r):
        if not state["up"]:
            raise httpx.ConnectError("down")
        return clock_body(1.5)
    ctx = ctx_with(tmp_path, handler)
    t = Clock(0.0)
    mon = ProviderMonitor(repr(1.5), every_real_s=10, give_up_real_s=30, real_now=t)
    t.t = 10.0
    await mon.check(ctx)                       # fails at t=10
    t.t = 20.0
    state["up"] = True
    await mon.check(ctx)                       # recovered: failure window resets
    state["up"] = False
    for t.t in (30.0, 40.0, 50.0):
        await mon.check(ctx)
    assert not ctx.stop.is_set()               # down 20 s < 30 s
    t.t = 60.0
    await mon.check(ctx)
    assert ctx.stop.is_set() and ctx.exit_code == EXIT_FATAL


async def test_stuck_live_row_reported_once(tmp_path):
    ctx = ctx_with(tmp_path, lambda r: httpx.Response(500))
    rid = claim_attempt(ctx.conn, "c_acme_renewals", "ren_0001", RULES, ctx.sim_now()).request_id
    ctx.clock.t += timedelta(seconds=30 * 600)            # exactly 30 real s: not yet
    assert report_stuck(ctx) == []
    ctx.clock.t += timedelta(seconds=1)
    assert report_stuck(ctx) == [rid]
    assert report_stuck(ctx) == []                        # once per request_id
