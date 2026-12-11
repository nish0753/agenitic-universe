from datetime import datetime, timedelta, timezone

import pytest

from solution.domain.clock import (
    ClockParams,
    params_from_clock_response,
    provider_run_id,
    real_elapsed,
    real_seconds,
    sim_at,
    sim_seconds,
)

IST = timezone(timedelta(hours=5, minutes=30))
SIM_START = datetime(2026, 11, 12, 17, 30, tzinfo=IST)  # Thu 17:30 IST
REAL_EPOCH = 1_794_397_432.60

# Shape of the provider's GET /v1/clock response (README example).
CLOCK_BODY = {
    "sim_now": "2026-11-12T17:45:26+05:30",
    "speed": 600.0,
    "sim_epoch": "2026-11-12T17:30:00+05:30",
    "real_epoch": REAL_EPOCH,
}


@pytest.fixture
def params() -> ClockParams:
    return ClockParams(sim_epoch=SIM_START, real_epoch=REAL_EPOCH, speed=600.0)


def test_sim_time_at_epoch_is_sim_start(params):
    assert sim_at(params, REAL_EPOCH) == SIM_START


def test_one_real_second_is_ten_sim_minutes_at_600x(params):
    assert sim_at(params, REAL_EPOCH + 1.0) == SIM_START + timedelta(minutes=10)


def test_retry_wait_of_60_sim_minutes_is_6_real_seconds(params):
    assert real_seconds(params, 60 * 60) == pytest.approx(6.0)
    assert sim_seconds(params, 6.0) == pytest.approx(3600)


def test_real_elapsed_between_sim_instants(params):
    # 30 sim minutes at 600x = 3 real seconds (the 404 quiet period)
    dialed = SIM_START
    assert real_elapsed(params, dialed, dialed + timedelta(minutes=30)) == pytest.approx(3.0)


def test_params_parsed_from_provider_response():
    p = params_from_clock_response(CLOCK_BODY)
    assert p == ClockParams(sim_epoch=SIM_START, real_epoch=REAL_EPOCH, speed=600.0)
    assert p.sim_epoch.utcoffset() == timedelta(hours=5, minutes=30)


def test_run_id_changes_only_when_provider_restarts():
    same_run_later = dict(CLOCK_BODY, sim_now="2026-11-12T19:00:00+05:30")
    restarted = dict(CLOCK_BODY, real_epoch=REAL_EPOCH + 500)
    assert provider_run_id(CLOCK_BODY) == provider_run_id(same_run_later)
    assert provider_run_id(CLOCK_BODY) != provider_run_id(restarted)


def test_rejects_naive_epoch_and_bad_speed():
    with pytest.raises(ValueError):
        ClockParams(sim_epoch=datetime(2026, 11, 12, 17, 30), real_epoch=0.0, speed=600.0)
    with pytest.raises(ValueError):
        ClockParams(sim_epoch=SIM_START, real_epoch=0.0, speed=0)
