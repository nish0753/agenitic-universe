"""Shared fixtures: rule objects mirroring assignment-b-workflow/fixtures/campaigns.json.

Built by hand (the loader is step 2) so domain tests stay independent of file I/O.
"""
from datetime import datetime, time, timedelta, timezone

import pytest

from solution.domain.models import Campaign, RetryPolicy, Rules, Settings, Tenant, Window

IST = timezone(timedelta(hours=5, minutes=30))

WEEKDAYS = frozenset({"mon", "tue", "wed", "thu", "fri"})
MON_SAT = WEEKDAYS | {"sat"}
ALL_DAYS = MON_SAT | {"sun"}


def ist(day: int, hh: int, mm: int = 0, ss: int = 0) -> datetime:
    """An instant in Nov 2026 IST. 12 Nov 2026 is a Thursday; 16 Nov is a Monday."""
    return datetime(2026, 11, day, hh, mm, ss, tzinfo=IST)


def make_rules(**campaign_windows: Window) -> Rules:
    """The real fixture rules, with optional extra synthetic campaigns."""
    campaigns = {
        "c_acme_renewals": Campaign("c_acme_renewals", "acme_insurance",
                                    Window(time(10, 0), time(19, 0), MON_SAT), 3),
        "c_acme_feedback": Campaign("c_acme_feedback", "acme_insurance",
                                    Window(time(11, 0), time(20, 30), ALL_DAYS), 3),
        "c_zen_winback": Campaign("c_zen_winback", "zen_retail",
                                  Window(time(9, 30), time(18, 0), WEEKDAYS), 3),
    }
    for cid, window in campaign_windows.items():
        campaigns[cid] = Campaign(cid, "acme_insurance", window, 3)
    return Rules(
        tz=IST,
        regulatory=Window(time(9, 0), time(21, 0)),
        retry=RetryPolicy({"no_answer": 60, "busy": 60, "failed": 15}),
        tenants={"acme_insurance": Tenant("acme_insurance", 4),
                 "zen_retail": Tenant("zen_retail", 3)},
        campaigns=campaigns,
        settings=Settings(),
    )


@pytest.fixture
def rules() -> Rules:
    return make_rules()


@pytest.fixture
def anyio_backend():
    """Async tests run on asyncio (the service's own loop)."""
    return "asyncio"
