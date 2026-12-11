"""Simulated time. The only place real time is turned into sim time.

The provider's clock is  sim_now = sim_epoch + (real_now - real_epoch) * speed.
The real timestamp is always passed in, so this module stays pure and tests can use a
fake clock. The caller (runtime) is the only code that reads time.time().

Clock params are fetched fresh from GET /v1/clock on every startup and are never
persisted: the provider keeps running across our restarts, and at 600x a one-second
error is a ten-minute error.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Mapping


@dataclass(frozen=True)
class ClockParams:
    sim_epoch: datetime  # tz-aware sim instant that corresponds to real_epoch
    real_epoch: float    # provider's time.time() at its start
    speed: float         # sim seconds per real second

    def __post_init__(self) -> None:
        if self.sim_epoch.tzinfo is None:
            raise ValueError("sim_epoch must be timezone-aware")
        if self.speed <= 0:
            raise ValueError("speed must be > 0")


def params_from_clock_response(body: Mapping[str, Any]) -> ClockParams:
    """Build ClockParams from the JSON body of GET /v1/clock."""
    return ClockParams(
        sim_epoch=datetime.fromisoformat(body["sim_epoch"]),
        real_epoch=float(body["real_epoch"]),
        speed=float(body["speed"]),
    )


def provider_run_id(body: Mapping[str, Any]) -> str:
    """Identifier for one provider run, from GET /v1/clock.

    Deliberately a different name and type from ClockParams: this string is only ever
    compared for equality (did the provider restart?), never used in time arithmetic.
    """
    return repr(float(body["real_epoch"]))


def sim_at(params: ClockParams, real_ts: float) -> datetime:
    """The simulated instant at real time `real_ts` (a time.time() value)."""
    return params.sim_epoch + timedelta(seconds=(real_ts - params.real_epoch) * params.speed)


def real_seconds(params: ClockParams, sim_seconds: float) -> float:
    """How many real seconds a simulated duration takes (for sleeps)."""
    return sim_seconds / params.speed


def sim_seconds(params: ClockParams, real_secs: float) -> float:
    """How many simulated seconds pass in `real_secs` real seconds."""
    return real_secs * params.speed


def real_elapsed(params: ClockParams, since_sim: datetime, now_sim: datetime) -> float:
    """Real seconds between two sim instants, e.g. the 404 quiet period since dialed_at_sim."""
    return (now_sim - since_sim).total_seconds() / params.speed
