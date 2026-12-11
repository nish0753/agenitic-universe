"""The ONE way a sim instant goes to or comes from SQLite.

Format: IST, always with microseconds, e.g. 2026-11-12T17:30:00.000000+05:30.

Why: a bare datetime.isoformat() drops zero microseconds, so a zero-microsecond instant
would have two spellings ("...:00+05:30" and "...:00.000000+05:30"). Text order still
matches time order, but EQUALITY breaks: '...:00.000000+05:30' <= '...:00+05:30' is
False, so `WHERE ready_at <= :now` would skip a lead whose ready_at is exactly now.

Rule: every stored time AND every query parameter goes through to_db. Never pass a raw
datetime or a bare isoformat() string to a query.

The storage offset is representation only (fixed so every value has one spelling, and
IST so the DB reads naturally). Business rules use Rules.tz.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

STORAGE_TZ = timezone(timedelta(hours=5, minutes=30))


def to_db(dt: datetime | None) -> str | None:
    """Aware datetime -> fixed-format text. None passes through (nullable columns)."""
    if dt is None:
        return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"refusing naive datetime {dt!r}: all sim times must be tz-aware")
    return dt.astimezone(STORAGE_TZ).isoformat(timespec="microseconds")


def from_db(text: str | None) -> datetime | None:
    """Fixed-format text -> aware datetime. None passes through."""
    if text is None:
        return None
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        raise ValueError(f"stored time {text!r} has no offset")
    return dt
