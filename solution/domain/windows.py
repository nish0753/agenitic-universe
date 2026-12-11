"""Calling windows (R1). Pure: instants in, booleans / instants out.

On any local day, a call may START in

    [ max(campaign.start, regulatory.start),  min(campaign.end, regulatory.end) - cutoff )

provided the day is allowed by the campaign (and by the regulatory window, if it ever
lists days). The cutoff (Settings.start_cutoff_seconds) keeps us clear of the close:
at 600x one HTTP round trip is minutes of sim time. A call already running at close
may finish; this module only governs starts.

We deliberately do NOT use the provider's 120 s grace on either side: it is slack for
clock skew, not budget.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from .models import DAYS, Campaign, Rules, Window

SEARCH_DAYS = 8  # a full week plus one day covers any weekly schedule


def _day_allowed(window: Window, day: date) -> bool:
    return window.days is None or DAYS[day.weekday()] in window.days


def startable_interval(day: date, campaign: Campaign, rules: Rules) -> tuple[datetime, datetime] | None:
    """[first_start, last_start) on local `day`, or None if no call may start that day."""
    regulatory, own = rules.regulatory, campaign.window
    if not (_day_allowed(own, day) and _day_allowed(regulatory, day)):
        return None
    open_at = datetime.combine(day, max(own.start, regulatory.start), tzinfo=rules.tz)
    close_at = datetime.combine(day, min(own.end, regulatory.end), tzinfo=rules.tz)
    last_start = close_at - timedelta(seconds=rules.settings.start_cutoff_seconds)
    if open_at >= last_start:
        return None
    return open_at, last_start


def can_start(t: datetime, campaign: Campaign, rules: Rules) -> bool:
    """May a call for this campaign be started at sim instant t?"""
    local = t.astimezone(rules.tz)
    interval = startable_interval(local.date(), campaign, rules)
    return interval is not None and interval[0] <= local < interval[1]


def effective_open(t: datetime, campaign: Campaign, rules: Rules) -> datetime | None:
    """Earliest instant >= t at which can_start is true; None if none within SEARCH_DAYS."""
    local = t.astimezone(rules.tz)
    for offset in range(SEARCH_DAYS + 1):
        interval = startable_interval(local.date() + timedelta(days=offset), campaign, rules)
        if interval is None:
            continue
        first_start, last_start = interval
        if offset > 0 or local < first_start:
            return first_start
        if local < last_start:
            return local  # already open
        # today's window has passed; try tomorrow
    return None
