"""Mid-run health: is the provider still the one we started with, and is any live row stuck?

ProviderMonitor   every ~10 real s, GET /v1/clock. A different `real_epoch` means the
                  provider restarted: its state (calls, attempts, DND) no longer matches ours,
                  so abort loudly (EXIT_FATAL). Fetch failures are tolerated with a WARNING;
                  ~30 real s of consecutive failures abort too (provider gone).
report_stuck      ruling 4: a live row older than 30 real s gets ONE ERROR line (per
                  request_id), so a resolver that cannot settle something is visible.
"""
from __future__ import annotations

import time
from typing import Callable

import httpx

from solution.domain.clock import provider_run_id
from solution.provider.client import ProviderError
from solution.runtime.context import EXIT_FATAL, Runtime
from solution.store.db import LIVE
from solution.store.times import from_db


class ProviderMonitor:
    def __init__(self, run_id: str, every_real_s: float = 10.0, give_up_real_s: float = 30.0,
                 real_now: Callable[[], float] = time.monotonic):
        self.run_id = run_id
        self.every = every_real_s
        self.give_up = give_up_real_s
        self.real_now = real_now
        self._next = real_now() + every_real_s
        self._failing_since: float | None = None

    async def check(self, ctx: Runtime) -> bool:
        """Returns True if a check ran. Aborts ctx on restart or a dead provider."""
        now = self.real_now()
        if now < self._next:
            return False
        self._next = now + self.every
        try:
            body = await ctx.client.get_clock()
        except (httpx.HTTPError, ProviderError) as exc:
            self._failing_since = self._failing_since or now
            down_for = now - self._failing_since
            ctx.log.warning("provider_check_failed", error=repr(exc), down_real_s=round(down_for, 1))
            if down_for >= self.give_up:
                ctx.abort(EXIT_FATAL, "provider_unreachable", down_real_s=round(down_for, 1))
            return True
        self._failing_since = None
        seen = provider_run_id(body)
        if seen != self.run_id:
            ctx.abort(EXIT_FATAL, "provider_restarted", started_with=self.run_id, now_running=seen)
        return True


def report_stuck(ctx: Runtime, threshold_real_s: float = 30.0) -> list[str]:
    """One ERROR per live row older than threshold (real seconds, via ctx.speed)."""
    now = ctx.sim_now()
    stuck = []
    for r in ctx.conn.execute(f"SELECT request_id, campaign_id, lead_id, status, http_status, dialed_at_sim"
                              f" FROM attempts WHERE status IN {LIVE}"):
        if r["request_id"] in ctx.stuck_reported:
            continue
        age_real = (now - from_db(r["dialed_at_sim"])).total_seconds() / ctx.speed
        if age_real > threshold_real_s:
            ctx.stuck_reported.add(r["request_id"])
            stuck.append(r["request_id"])
            ctx.log.error("live_row_stuck", request_id=r["request_id"], campaign_id=r["campaign_id"],
                          lead_id=r["lead_id"], status=r["status"], http_status=r["http_status"],
                          age_real_s=round(age_real, 1))
    return stuck
