"""What a POST /v1/calls can tell us. Pure data; the client builds these, the store applies them.

Rejections are classified by the body's `error` field, never by HTTP status: only the
eight kinds below are recorded as violations by the provider's reject(); `unknown_lead`
(422) and the 400s are not (server.py create_call).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Union

VIOLATION_KINDS = frozenset({
    "outside_calling_window",
    "dnd_violation",
    "dial_after_terminal",
    "max_attempts_exceeded",
    "concurrent_dial_same_phone",
    "tenant_concurrency_exceeded",
    "retry_too_early",
    "callback_too_early",
})


@dataclass(frozen=True)
class Accepted:
    """201 (new call) or 200 (same request_id replayed: the existing call)."""
    call_sid: str
    http_status: int


@dataclass(frozen=True)
class NotPlaced:
    """503: transient, the call was definitely not placed."""
    http_status: int


@dataclass(frozen=True)
class Unknown:
    """504, a timeout or a transport error: the call may or may not exist.

    http_status is None when no HTTP response was seen at all, which is what makes a
    later 404 untrustworthy (architecture.md, Resolving an Ambiguous Attempt)."""
    http_status: int | None
    reason: str


@dataclass(frozen=True)
class Rejected:
    """The provider refused the request (4xx with an `error`)."""
    error: str
    detail: Any
    http_status: int
    body: Any

    @property
    def is_violation(self) -> bool:
        return self.error in VIOLATION_KINDS


PlaceOutcome = Union[Accepted, NotPlaced, Unknown, Rejected]
