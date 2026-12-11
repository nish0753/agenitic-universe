"""End to end, offline: our real loop + webhook app against FakeProvider on a manual clock."""
import asyncio
import csv
import io
import json
from datetime import datetime, timedelta

import httpx
import pytest

import solution.main as main_module
from solution.config import fixtures_hash, load_leads, load_rules, load_webhook_secret
from solution.main import (
    PROVIDER_RUN_KEY, ProviderRestarted, check_provider_run, finish, main_async, parse_args, run_loop,
)
from solution.provider.client import ProviderClient, ProviderError
from solution.runtime.context import EXIT_FATAL, EXIT_OK, EXIT_STRICT, Runtime, RuntimeSettings
from solution.runtime.log import JsonLogger
from solution.runtime.output import HEADER
from solution.runtime.webhook import create_app
from solution.store.db import connect, meta_get, meta_set
from solution.store.loader import load_fixtures
from solution.store.queries import journal_counts
from solution.tests.fake_provider import FakeProvider

pytestmark = pytest.mark.anyio
SECRET = load_webhook_secret()
STEP = timedelta(minutes=3)


class Clock:
    def __init__(self, t: datetime):
        self.t = t

    def __call__(self) -> datetime:
        return self.t


def build(tmp_path, strict=False, handler=None, chaos=0.0, seed=7):
    clock = Clock(datetime.fromisoformat("2026-11-12T17:30:00+05:30"))  # sim_start (Thu)
    fake = FakeProvider(clock, chaos=chaos, seed=seed)
    conn = connect(tmp_path / "d.sqlite")
    load_fixtures(conn, load_leads(), fixtures_hash())
    out = io.StringIO()
    ctx = Runtime(conn=conn, rules=load_rules(),
                  client=ProviderClient("http://fake", transport=httpx.MockTransport(handler or fake.handler)),
                  log=JsonLogger(out, sim_now=clock), sim_now=clock, webhook_secret=SECRET,
                  callback_url="http://dispatcher/webhooks/telephony", strict=strict,
                  settings=RuntimeSettings(tick_real_s=0, progress_every_sim_s=6 * 3600,
                                           resolve_every_real_s=0), speed=600.0)
    app = create_app(ctx)

    async def on_tick():
        if ctx.tasks:                          # POSTs land at the sim instant they were claimed
            await asyncio.gather(*list(ctx.tasks), return_exceptions=True)
        await fake.end_due_calls(app, SECRET)
        clock.t += STEP
        if clock.t - datetime.fromisoformat("2026-11-12T17:30:00+05:30") > timedelta(days=10):
            ctx.abort(EXIT_FATAL, "test_runaway")

    return ctx, fake, out, on_tick


def events(out, name):
    return [json.loads(l) for l in out.getvalue().splitlines() if json.loads(l)["event"] == name]


async def test_full_run_zero_violations_and_csv_matches_provider(tmp_path):
    ctx, fake, out, on_tick = build(tmp_path)
    await run_loop(ctx, on_tick=on_tick)
    assert not ctx.stop.is_set(), events(out, "abort")
    csv_path = tmp_path / "final_state.csv"
    assert await finish(ctx, csv_path) == EXIT_OK

    assert fake.violations == []
    assert all(fake.max_seen[t] <= n for t, n in fake.limits.items())
    with open(csv_path, newline="") as fh:
        rows = list(csv.reader(fh))
    assert rows[0] == HEADER
    assert rows[1:] == fake.expected_leads()
    assert {r[2] for r in rows[1:]} <= {"completed", "exhausted", "dnd_blocked"}
    # the run exercised the interesting paths, not just first-call completions
    dispositions = {c.disposition for c in fake.calls.values()}
    assert {"callback_requested", "dnd"} <= dispositions
    assert any(a > 1 for a in fake.attempts.values())
    assert any(r[2] == "dnd_blocked" for r in rows[1:])   # R8 fan-out reached the CSV
    done = events(out, "run_complete")[0]
    assert done["rows"] == len(fake.leads)
    assert done["journal"] == journal_counts(ctx.conn)
    assert done["journal"]["webhook_applied"] == len(fake.calls)
    assert done["journal"]["rejection"] == 0


async def test_strict_aborts_on_first_violation_and_writes_no_csv(tmp_path):
    def always_reject(request):
        if request.url.path == "/v1/calls":
            return httpx.Response(429, json={"error": "tenant_concurrency_exceeded", "detail": "x"})
        return httpx.Response(404)
    ctx, fake, out, on_tick = build(tmp_path, strict=True, handler=always_reject)
    await run_loop(ctx, on_tick=on_tick)
    csv_path = tmp_path / "final_state.csv"
    assert await finish(ctx, csv_path) == EXIT_STRICT
    assert not csv_path.exists()
    assert events(out, "run_aborted")[0]["journal"]["rejection"] >= 1


def test_provider_run_recorded_then_mismatch_refused(tmp_path):
    conn = connect(tmp_path / "d.sqlite")
    check_provider_run(conn, "1.0")
    check_provider_run(conn, "1.0")                       # restart, same provider run
    assert meta_get(conn, PROVIDER_RUN_KEY) == "1.0"
    with pytest.raises(ProviderRestarted, match="Run with --reset"):
        check_provider_run(conn, "2.0")


def test_cli_defaults():
    a = parse_args([])
    assert (a.provider, a.port, a.strict) == ("http://127.0.0.1:8099", 8200, False)
    assert parse_args(["--strict", "--port", "9000"]).strict
    assert parse_args(["--reset"]).reset


@pytest.mark.parametrize(("skip_initial_resolve", "expected_resolves"), [(False, 1), (True, 0)])
async def test_run_loop_can_skip_only_the_post_startup_initial_resolve(
    tmp_path, monkeypatch, skip_initial_resolve, expected_resolves
):
    ctx, _, _, _ = build(tmp_path)
    ctx.settings = RuntimeSettings(tick_real_s=0, resolve_every_real_s=0.5)
    resolves = []

    async def fake_resolve(_ctx):
        resolves.append(True)

    async def fake_claim(_ctx):
        pass

    async def stop_after_tick():
        ctx.stop.set()

    monkeypatch.setattr(main_module, "resolve_and_sweep", fake_resolve)
    monkeypatch.setattr(main_module, "claim_and_dial", fake_claim)
    await run_loop(ctx, on_tick=stop_after_tick, skip_initial_resolve=skip_initial_resolve,
                   real_now=lambda: 100.0)

    assert len(resolves) == expected_resolves


async def test_startup_failure_is_a_clean_fatal_exit(tmp_path):
    out = io.StringIO()
    args = parse_args(["--campaigns", str(tmp_path / "missing.json"), "--db", str(tmp_path / "d.sqlite")])
    assert await main_async(args, stream=out) == EXIT_FATAL
    line = json.loads(out.getvalue().splitlines()[-1])
    assert line["event"] == "startup_failed"


async def test_webhook_server_failure_to_start_is_fatal(tmp_path, monkeypatch):
    class FakeClient:
        def __init__(self, _provider):
            pass

        async def get_clock(self):
            return {
                "sim_epoch": "2026-11-12T17:30:00+05:30",
                "real_epoch": main_module.time.time(),
                "speed": 600.0,
            }

        async def aclose(self):
            pass

    class FailedServer:
        def __init__(self, _config):
            self.started = False

        async def serve(self, sockets):
            return

    monkeypatch.setattr(main_module, "ProviderClient", FakeClient)
    monkeypatch.setattr(main_module.uvicorn, "Server", FailedServer)
    monkeypatch.setattr(main_module, "_bind", lambda host, port: object())
    out = io.StringIO()
    args = parse_args(["--db", str(tmp_path / "d.sqlite"), "--port", "0"])

    assert await main_async(args, stream=out) == EXIT_FATAL
    line = json.loads(out.getvalue().splitlines()[-1])
    assert line["event"] == "startup_failed"
    assert line["reason"] == "webhook_server_failed_to_start"


async def test_reset_removes_state_before_startup(tmp_path):
    db_path = tmp_path / "d.sqlite"
    out_path = tmp_path / "final_state.csv"
    db_path.write_text("old db")
    out_path.write_text("old csv")
    out = io.StringIO()
    args = parse_args([
        "--reset",
        "--campaigns", str(tmp_path / "missing.json"),
        "--db", str(db_path),
        "--out", str(out_path),
    ])

    assert await main_async(args, stream=out) == EXIT_FATAL
    assert not db_path.exists()
    assert not out_path.exists()


async def test_reset_refuses_same_provider_run_and_preserves_state(tmp_path, monkeypatch):
    db_path = tmp_path / "d.sqlite"
    out_path = tmp_path / "final_state.csv"
    conn = connect(db_path)
    meta_set(conn, PROVIDER_RUN_KEY, "1.0")
    conn.close()
    out_path.write_text("existing csv\n")
    closed = []

    class SameRunClient:
        def __init__(self, _provider):
            pass

        async def get_clock(self):
            return {"real_epoch": 1.0}

        async def aclose(self):
            closed.append(True)

    monkeypatch.setattr(main_module, "ProviderClient", SameRunClient)
    args = parse_args([
        "--reset", "--db", str(db_path), "--out", str(out_path),
        "--campaigns", str(tmp_path / "missing.json"),
    ])
    out = io.StringIO()

    assert await main_async(args, stream=out) == EXIT_FATAL
    line = json.loads(out.getvalue().splitlines()[-1])
    assert line["event"] == "startup_failed"
    assert line["error"] == "ProviderNotRestarted"
    assert line["detail"] == (
        "provider has not restarted (same provider_run_id); "
        "restart the provider before running with --reset."
    )
    assert line["exit_code"] == EXIT_FATAL
    assert db_path.exists()
    assert out_path.read_text() == "existing csv\n"
    conn = connect(db_path)
    try:
        assert meta_get(conn, PROVIDER_RUN_KEY) == "1.0"
    finally:
        conn.close()
    assert closed == [True]


async def test_reset_after_provider_restart_wipes_state(tmp_path, monkeypatch):
    db_path = tmp_path / "d.sqlite"
    out_path = tmp_path / "final_state.csv"
    conn = connect(db_path)
    meta_set(conn, PROVIDER_RUN_KEY, "1.0")
    conn.close()
    out_path.write_text("existing csv\n")
    closed = []

    class NewRunClient:
        def __init__(self, _provider):
            pass

        async def get_clock(self):
            return {"real_epoch": 2.0}

        async def aclose(self):
            closed.append(True)

    monkeypatch.setattr(main_module, "ProviderClient", NewRunClient)
    args = parse_args([
        "--reset", "--db", str(db_path), "--out", str(out_path),
        "--campaigns", str(tmp_path / "missing.json"),
    ])
    out = io.StringIO()

    assert await main_async(args, stream=out) == EXIT_FATAL
    assert not db_path.exists()
    assert not out_path.exists()
    assert len(closed) == 2  # guard client and startup client both close


@pytest.mark.parametrize("provider_error", [
    ProviderError("clock unavailable"),
    httpx.ConnectError("clock unavailable"),
])
async def test_reset_provider_clock_failure_preserves_state(tmp_path, monkeypatch, provider_error):
    db_path = tmp_path / "d.sqlite"
    out_path = tmp_path / "final_state.csv"
    conn = connect(db_path)
    meta_set(conn, PROVIDER_RUN_KEY, "1.0")
    conn.close()
    out_path.write_text("existing csv\n")
    closed = []

    class FailingClockClient:
        def __init__(self, _provider):
            pass

        async def get_clock(self):
            raise provider_error

        async def aclose(self):
            closed.append(True)

    monkeypatch.setattr(main_module, "ProviderClient", FailingClockClient)
    args = parse_args(["--reset", "--db", str(db_path), "--out", str(out_path)])
    out = io.StringIO()

    assert await main_async(args, stream=out) == EXIT_FATAL
    line = json.loads(out.getvalue().splitlines()[-1])
    assert line["event"] == "startup_failed"
    assert line["error"] == type(provider_error).__name__
    assert db_path.exists()
    assert out_path.read_text() == "existing csv\n"
    assert closed == [True]


@pytest.mark.parametrize("chaos, seed", [(1.0, 7), (1.0, 11), (3.0, 7), (3.0, 23)])
async def test_chaos_run_zero_violations_and_csv_matches(tmp_path, chaos, seed):
    """Step 4 offline done-test: 503s, 504s before/after registering, POST timeouts,
    lost and duplicated webhooks -- and still 0 violations and an exact CSV."""
    ctx, fake, out, on_tick = build(tmp_path, chaos=chaos, seed=seed)
    await run_loop(ctx, on_tick=on_tick)
    assert not ctx.stop.is_set(), events(out, "abort")
    csv_path = tmp_path / "final_state.csv"
    assert await finish(ctx, csv_path) == EXIT_OK

    assert fake.violations == []
    assert all(fake.max_seen[t] <= n for t, n in fake.limits.items())
    with open(csv_path, newline="") as fh:
        assert list(csv.reader(fh))[1:] == fake.expected_leads()
    j = events(out, "run_complete")[0]["journal"]
    assert j["rejection"] == 0
    if chaos >= 3.0:   # enough failures that every machine path must have run
        assert {"503", "504_pre", "504_post", "webhook_lost"} <= set(fake.stats), fake.stats
        assert j["ambiguous_resolved"] > 0 and j["lost_webhook_recovered"] > 0
        assert j["webhook_duplicate"] > 0
    assert not events(out, "live_row_stuck")
