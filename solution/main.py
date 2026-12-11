"""Entry point:  python -m solution.main [--strict] [--db PATH] [--out PATH] ...

Startup (step 5): lock -> clock -> DB -> provider-run check -> fixtures -> webhook
server -> one startup recovery pass -> loop. Use --reset for a new provider run.
Exit: every lead final AND no live attempt -> atomic CSV -> summary line from the journal.

Each tick: resolve ambiguous rows + sweep lost webhooks (every 0.5 real s) -> claim and
dial -> progress line / stall watchdog / mid-run provider check / stuck-row report.
"""
from __future__ import annotations

import argparse
import asyncio
import socket
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable

import httpx
import uvicorn

from solution.config import (
    DEFAULT_CAMPAIGNS, ConfigError, fixtures_hash, load_leads, load_rules, load_webhook_secret,
)
from solution.domain.clock import params_from_clock_response, provider_run_id, sim_at
from solution.provider.client import POST_TIMEOUT_S, ProviderClient, ProviderError
from solution.runtime.context import EXIT_FATAL, EXIT_OK, Runtime, RuntimeSettings
from solution.runtime.dispatcher import claim_and_dial, is_done
from solution.runtime.health import ProviderMonitor, report_stuck
from solution.runtime.log import JsonLogger
from solution.runtime.output import DEFAULT_OUT, write_final_state
from solution.runtime.progress import StallWatchdog, snapshot
from solution.runtime.process_lock import ProcessLocked, process_lock
from solution.runtime.resolver import resolve_and_sweep, startup_recovery
from solution.runtime.webhook import WEBHOOK_PATH, create_app
from solution.store.db import (
    DEFAULT_DB, SchemaVersionMismatch, connect, meta_get, meta_set, reset_dispatch_state,
)
from solution.store.loader import FixturesChanged, load_fixtures
from solution.store.queries import journal_counts

PROVIDER_RUN_KEY = "provider_run_id"


class ProviderRestarted(RuntimeError):
    """This database belongs to a different provider run."""


class ProviderNotRestarted(RuntimeError):
    """Refuse --reset when the provider still belongs to the stored run."""


def _stored_provider_run_id(db_path: Path) -> str | None:
    """Read the recorded provider run without creating or changing database state."""
    if not db_path.exists():
        return None
    try:
        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (PROVIDER_RUN_KEY,)).fetchone()
            return None if row is None else row[0]
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="python -m solution.main", description="Durable campaign dispatcher")
    ap.add_argument("--provider", default="http://127.0.0.1:8099", help="mock telephony base URL")
    ap.add_argument("--host", default="127.0.0.1", help="webhook server bind host")
    ap.add_argument("--port", type=int, default=8200, help="webhook server port")
    ap.add_argument("--callback-base", default=None,
                    help="base URL the provider calls back (default http://HOST:PORT)")
    ap.add_argument("--campaigns", type=Path, default=DEFAULT_CAMPAIGNS)
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--reset", action="store_true",
                    help="wipe dispatcher DB and final CSV, then start a fresh provider run")
    ap.add_argument("--strict", action="store_true",
                    help="dev: abort on the first violation-class rejection or unrecognised result")
    return ap.parse_args(argv)


def check_provider_run(conn, run_id: str) -> None:
    """First start records the provider run; a later start against another run refuses."""
    stored = meta_get(conn, PROVIDER_RUN_KEY)
    if stored is None:
        meta_set(conn, PROVIDER_RUN_KEY, run_id)
    elif stored != run_id:
        raise ProviderRestarted(
            f"database is from provider run {stored}, provider is now run {run_id}; "
            "the provider restarted and our state no longer matches it. Run with --reset.")


# --------------------------------------------------------------------------- the loop
async def run_loop(ctx: Runtime, *, watchdog: StallWatchdog | None = None,
                   on_tick: Callable[[], Awaitable[None]] | None = None,
                   server_task: asyncio.Task | None = None,
                   monitor: ProviderMonitor | None = None,
                   skip_initial_resolve: bool = False,
                   real_now: Callable[[], float] = time.monotonic) -> None:
    """Resolve/sweep -> claim -> (hooks) -> progress/watchdog/health -> sleep, until done
    or aborted. One loop, so freeing a slot never interleaves with claiming one.
    Exit needs every lead final AND no live row, so no final resolve pass is needed:
    when is_done is true there is nothing left to resolve."""
    last_progress: datetime | None = None
    next_resolve = (real_now() + ctx.settings.resolve_every_real_s
                    if skip_initial_resolve else 0.0)
    while not ctx.stop.is_set():
        if is_done(ctx.conn):
            return
        if real_now() >= next_resolve:
            await resolve_and_sweep(ctx)
            next_resolve = real_now() + ctx.settings.resolve_every_real_s
            if ctx.stop.is_set():
                return
        await claim_and_dial(ctx)
        if on_tick is not None:
            await on_tick()
        now = ctx.sim_now()
        if last_progress is None or (now - last_progress).total_seconds() >= ctx.settings.progress_every_sim_s:
            ctx.log.info("progress", **snapshot(ctx.conn, now, ctx.rules))
            last_progress = now
        if watchdog is not None and (stall := watchdog.check(ctx.conn, now, ctx.rules)):
            ctx.log.error("stall", **stall)
        report_stuck(ctx, ctx.settings.stuck_real_s)
        if monitor is not None:
            await monitor.check(ctx)
        if server_task is not None and server_task.done():
            ctx.abort(EXIT_FATAL, "webhook_server_died")
            return
        try:
            await asyncio.wait_for(ctx.stop.wait(), ctx.settings.tick_real_s)
        except TimeoutError:
            pass


async def drain(ctx: Runtime, timeout_s: float = POST_TIMEOUT_S + 2) -> None:
    """Let in-flight POSTs record their outcome (each is bounded by the POST timeout)."""
    if ctx.tasks:
        await asyncio.wait(list(ctx.tasks), timeout=timeout_s)


def summary(ctx: Runtime) -> dict:
    states = {r["state"]: r["n"] for r in ctx.conn.execute(
        "SELECT state, COUNT(*) AS n FROM leads GROUP BY state ORDER BY state")}
    return {"lead_states": states, "journal": journal_counts(ctx.conn)}


async def finish(ctx: Runtime, out: Path) -> int:
    await drain(ctx)
    if ctx.stop.is_set():
        ctx.log.error("run_aborted", exit_code=ctx.exit_code, **summary(ctx))
        return ctx.exit_code
    rows = write_final_state(ctx.conn, out)
    ctx.log.info("run_complete", csv=str(out), rows=rows, **summary(ctx))
    return EXIT_OK


# --------------------------------------------------------------------------- startup
def _bind(host: str, port: int) -> socket.socket:
    """Bind ourselves so a busy port is a clean fatal error (uvicorn would sys.exit in a task)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    sock.set_inheritable(True)
    return sock


async def _main_async_unlocked(args: argparse.Namespace, log: JsonLogger) -> int:
    client = ProviderClient(args.provider)
    conn = None
    try:
        try:
            rules = load_rules(args.campaigns)
            secret = load_webhook_secret(args.campaigns)
            leads = load_leads(args.campaigns)
            fx_hash = fixtures_hash(args.campaigns)
            body = await client.get_clock()  # fresh every start; never persisted
            params, run_id = params_from_clock_response(body), provider_run_id(body)
            sim_now = lambda: sim_at(params, time.time())  # noqa: E731
            log.set_sim_clock(sim_now)
            conn = connect(args.db)
            check_provider_run(conn, run_id)
            inserted = load_fixtures(conn, leads, fx_hash)
            sock = _bind(args.host, args.port)
        except (ConfigError, ProviderError, httpx.HTTPError, SchemaVersionMismatch,
                ProviderRestarted, FixturesChanged, OSError) as exc:
            log.error("startup_failed", error=type(exc).__name__, detail=str(exc), exit_code=EXIT_FATAL)
            return EXIT_FATAL

        callback_base = args.callback_base or f"http://{args.host}:{args.port}"
        ctx = Runtime(conn=conn, rules=rules, client=client, log=log, sim_now=sim_now,
                      webhook_secret=secret, callback_url=callback_base + WEBHOOK_PATH,
                      strict=args.strict, settings=RuntimeSettings(), speed=params.speed)
        server = uvicorn.Server(uvicorn.Config(create_app(ctx), log_level="warning", lifespan="off"))
        server_task = asyncio.create_task(server.serve(sockets=[sock]))
        while not server.started and not server_task.done():
            await asyncio.sleep(0.01)
        if not server.started:
            detail = None
            if server_task.cancelled():
                detail = "webhook server task was cancelled during startup"
            elif (exc := server_task.exception()) is not None:
                detail = repr(exc)
            log.error("startup_failed", reason="webhook_server_failed_to_start",
                      detail=detail, exit_code=EXIT_FATAL)
            return EXIT_FATAL
        log.info("started", provider=args.provider, provider_run_id=run_id, speed=params.speed,
                 callback_url=ctx.callback_url, db=str(args.db), leads_inserted=inserted,
                 strict=args.strict)

        await startup_recovery(ctx)
        await run_loop(ctx, watchdog=StallWatchdog(ctx.settings.stall_real_s), server_task=server_task,
                       monitor=ProviderMonitor(run_id, ctx.settings.provider_check_real_s),
                       skip_initial_resolve=True)
        code = await finish(ctx, args.out)

        server.should_exit = True
        await asyncio.wait([server_task], timeout=5)
        return code
    finally:
        await client.aclose()
        if conn is not None:
            conn.close()


async def main_async(args: argparse.Namespace, stream=None) -> int:
    log = JsonLogger(stream)
    lock_path = args.db.with_name(args.db.name + ".lock")
    try:
        with process_lock(lock_path):
            if args.reset:
                stored = _stored_provider_run_id(args.db)
                if stored is not None:
                    client = ProviderClient(args.provider)
                    try:
                        body = await client.get_clock()
                        if provider_run_id(body) == stored:
                            raise ProviderNotRestarted(
                                "provider has not restarted (same provider_run_id); "
                                "restart the provider before running with --reset.")
                    except ProviderNotRestarted as exc:
                        log.error("startup_failed", error="ProviderNotRestarted", detail=str(exc),
                                  exit_code=EXIT_FATAL)
                        return EXIT_FATAL
                    except (ProviderError, httpx.HTTPError) as exc:
                        log.error("startup_failed", error=type(exc).__name__, detail=str(exc),
                                  exit_code=EXIT_FATAL)
                        return EXIT_FATAL
                    finally:
                        await client.aclose()
                reset_dispatch_state(args.db, args.out)
                log.info("reset", db=str(args.db), out=str(args.out))
            return await _main_async_unlocked(args, log)
    except ProcessLocked as exc:
        log.error("startup_failed", error=type(exc).__name__, detail=str(exc), exit_code=EXIT_FATAL)
        return EXIT_FATAL


def main(argv: list[str] | None = None) -> None:
    sys.exit(asyncio.run(main_async(parse_args(argv))))


if __name__ == "__main__":
    main()
