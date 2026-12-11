import io
import json

from solution.runtime.log import JsonLogger
from solution.tests.conftest import ist


def test_every_line_has_real_and_sim_time_and_separate_ids():
    out = io.StringIO()
    log = JsonLogger(out, sim_now=lambda: ist(12, 17, 30), real_now=lambda: 0.0)
    log.info("attempt_claimed", request_id="c:l:1", campaign_id="c", lead_id="l", phone=None)
    line = json.loads(out.getvalue())
    assert line == {"ts": "1970-01-01T00:00:00.000+00:00", "sim_now": "2026-11-12T17:30:00+05:30",
                    "level": "INFO", "event": "attempt_claimed",
                    "request_id": "c:l:1", "campaign_id": "c", "lead_id": "l"}


def test_one_json_object_per_line():
    out = io.StringIO()
    log = JsonLogger(out)
    log.error("a", detail={"x": 1})
    log.warning("b")
    lines = out.getvalue().splitlines()
    assert [json.loads(l)["level"] for l in lines] == ["ERROR", "WARNING"]
    assert json.loads(lines[0])["sim_now"] is None  # before the clock is known
