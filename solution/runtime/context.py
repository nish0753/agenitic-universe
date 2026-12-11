"""Everything the running service shares, in one object.

Holds NOTHING authoritative: the database is the only source of truth. What lives here
is wiring (connection, client, lock, logger), configuration, and in-memory values that
are never reported as run totals (architecture.md, the counter rule).
"""
from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable

from solution.domain.models import Rules
from solution.provider.client import ProviderClient
from solution.runtime.log import JsonLogger

# Exit codes
EXIT_OK = 0
EXIT_STRICT = 2          # --strict: violation-class rejection or unrecognised result
EXIT_FATAL = 3           # config/fixtures bug (unknown_lead), provider restarted, server died


@dataclass(frozen=True)
class RuntimeSettings:
    tick_real_s: float = 0.1               # control-loop sleep
    progress_every_sim_s: float = 30 * 60  # progress line cadence (sim time)
    stall_real_s: float = 5.0              # watchdog threshold
    quiet_real_s: float = 3.0              # resolver branch 4: 404 + NULL http_status + gates fail
    correction_hold_sim_s: float = 15 * 60 # corrections: conservative hold when detail can't say
    resolve_every_real_s: float = 0.5      # resolver + sweeper cadence (0 = every tick, tests)
    provider_check_real_s: float = 10.0    # mid-run GET /v1/clock
    stuck_real_s: float = 30.0             # live row older than this -> one ERROR (ruling 4)
    sweep_after_sim_s: float = 8 * 60      # sweeper: active rows older than this are looked up
                                           # (longest mock call: 30 s ring + 360 s talk = 6.5 min)


@dataclass
class Runtime:
    conn: sqlite3.Connection
    rules: Rules
    client: ProviderClient
    log: JsonLogger
    sim_now: Callable[[], datetime]
    webhook_secret: str
    callback_url: str
    strict: bool = False
    settings: RuntimeSettings = field(default_factory=RuntimeSettings)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    exit_code: int = EXIT_OK
    tasks: set = field(default_factory=set)  # in-flight POST tasks (kept so they aren't GC'd)
    # request_ids whose POST is awaiting a reply IN THIS PROCESS. The resolver skips their
    # `dialing` rows; empty after a restart, so every `dialing` row is then an orphan.
    # Never reported as a total (the counter rule).
    inflight: set = field(default_factory=set)
    # tenant -> sim instant: tenant_concurrency_exceeded correction. Not claimed until then.
    # In memory on purpose: a restart re-derives counts from the DB anyway.
    tenant_hold_until: dict = field(default_factory=dict)
    stuck_reported: set = field(default_factory=set)  # request_ids already reported stuck
    speed: float = 600.0  # sim s per real s; main sets it from GET /v1/clock (never persisted)

    def abort(self, code: int, reason: str, **fields) -> None:
        """Ask the main loop to stop with `code`. Never sys.exit from inside a task."""
        if not self.stop.is_set():
            self.exit_code = code
            self.log.error("abort", reason=reason, exit_code=code, **fields)
            self.stop.set()
