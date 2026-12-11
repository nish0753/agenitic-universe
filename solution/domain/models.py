"""Statuses and rule objects. Pure data: no I/O, no clock.

Every business parameter (windows, limits, retry waits, max attempts) arrives here
from `campaigns.json` via the loader (step 2). Nothing in `domain/` hardcodes them.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time, tzinfo
from enum import StrEnum
from typing import Mapping

DAYS: tuple[str, ...] = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")  # index = weekday()


# --------------------------------------------------------------------------- statuses
class AttemptStatus(StrEnum):
    """Our record of one logical call attempt. This enum is the crash-safety mechanism."""

    DIALING = "dialing"        # row committed; POST in flight, or we died here
    UNKNOWN = "unknown"        # 504 / timeout / reset: may or may not exist at the provider
    ACTIVE = "active"          # provider confirmed; call running
    ENDED = "ended"            # result applied
    NOT_PLACED = "not_placed"  # confirmed never placed; re-armed later with the SAME request_id


# Holds a tenant slot and the phone; counts towards R4.
LIVE_STATUSES = frozenset({AttemptStatus.DIALING, AttemptStatus.UNKNOWN, AttemptStatus.ACTIVE})
# Counts towards R4 (`attempts_used`): pessimistic, ambiguous rows count until disproved.
COUNTED_STATUSES = LIVE_STATUSES | {AttemptStatus.ENDED}


class LeadState(StrEnum):
    PENDING = "pending"              # never dialled           (priority 2)
    RETRY_WAIT = "retry_wait"        # after no_answer/busy/failed (priority 1)
    CALLBACK_WAIT = "callback_wait"  # after callback_requested    (priority 0)
    COMPLETED = "completed"          # terminal disposition on this lead
    EXHAUSTED = "exhausted"          # max_attempts used, no terminal disposition
    DND_BLOCKED = "dnd_blocked"      # phone is DND via another lead


FINAL_STATES = frozenset({LeadState.COMPLETED, LeadState.EXHAUSTED, LeadState.DND_BLOCKED})


class CallStatus(StrEnum):
    """The provider's `status` for an ended call."""

    COMPLETED = "completed"  # customer answered; disposition is set
    NO_ANSWER = "no_answer"
    BUSY = "busy"
    FAILED = "failed"


@dataclass(frozen=True)
class CallResult:
    """The parts of a provider result (webhook body or lookup `result`) the rules need.

    Times are the provider's sim times, never our receipt time.
    """

    status: str                     # CallStatus value
    disposition: str | None         # set only when status == "completed"
    ended_at: datetime
    callback_at: datetime | None = None


# --------------------------------------------------------------------------- rules
@dataclass(frozen=True)
class Window:
    """Calls may START in [start, end) local time on `days`. days=None means every day."""

    start: time
    end: time
    days: frozenset[str] | None = None

    def __post_init__(self) -> None:
        if not self.start < self.end:
            raise ValueError(f"window start {self.start} must be before end {self.end}")
        if self.days is not None:
            unknown = set(self.days) - set(DAYS)
            if unknown:
                raise ValueError(f"unknown day names {sorted(unknown)}")


@dataclass(frozen=True)
class Tenant:
    tenant_id: str
    max_concurrent_calls: int

    def __post_init__(self) -> None:
        if self.max_concurrent_calls < 1:
            raise ValueError(f"{self.tenant_id}: max_concurrent_calls must be >= 1")


@dataclass(frozen=True)
class Campaign:
    campaign_id: str
    tenant_id: str
    window: Window
    max_attempts: int

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError(f"{self.campaign_id}: max_attempts must be >= 1")


@dataclass(frozen=True)
class RetryPolicy:
    """Minutes to wait after an unanswered call.

    Keys are bare CallStatus values: {"no_answer": 60, "busy": 60, "failed": 15}.
    campaigns.json spells them {"no_answer_minutes": 60, ...}; the loader (step 2)
    strips the `_minutes` suffix. Passing the raw keys through would make every
    lookup return None.
    """

    wait_minutes: Mapping[str, int]

    def minutes_after(self, status: str) -> int | None:
        """Wait for a retryable status, or None if the status is not retried by time."""
        return self.wait_minutes.get(status)


@dataclass(frozen=True)
class Settings:
    """Operational rules that are not in campaigns.json. One place to change them."""

    start_cutoff_seconds: int = 60  # never START a call this close to window close
    terminal_dispositions: frozenset[str] = frozenset(
        {"interested", "not_interested", "wrong_number", "dnd"}  # R7
    )
    dnd_disposition: str = "dnd"  # R8
    callback_disposition: str = "callback_requested"  # R6


@dataclass(frozen=True)
class Rules:
    """Everything the domain needs to decide, bundled. Built once by the loader."""

    tz: tzinfo                      # campaigns.json "timezone" (IST)
    regulatory: Window
    retry: RetryPolicy
    tenants: Mapping[str, Tenant]
    campaigns: Mapping[str, Campaign]
    settings: Settings = field(default_factory=Settings)

    def campaign(self, campaign_id: str) -> Campaign:
        return self.campaigns[campaign_id]

    def tenant_of(self, campaign_id: str) -> Tenant:
        return self.tenants[self.campaigns[campaign_id].tenant_id]
