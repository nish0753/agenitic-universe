"""Structured JSON lines on stdout. One line per transition, never per tick.

Every line carries real `ts` and `sim_now`: at 600x a 60-minute retry wait is six real
seconds, and nothing lines up without the simulated clock. Callers pass `request_id`,
`campaign_id`, `lead_id` as separate fields whenever an attempt or lead is involved.
No log file: `python -m solution.main | tee run.log` keeps one if wanted.
"""
from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timezone
from typing import Any, Callable, TextIO


class JsonLogger:
    def __init__(self, stream: TextIO | None = None,
                 sim_now: Callable[[], datetime] | None = None,
                 real_now: Callable[[], float] = time.time):
        self._stream = stream or sys.stdout
        self._sim_now = sim_now
        self._real_now = real_now

    def set_sim_clock(self, sim_now: Callable[[], datetime]) -> None:
        self._sim_now = sim_now

    def log(self, level: str, event: str, **fields: Any) -> None:
        line = {
            "ts": datetime.fromtimestamp(self._real_now(), timezone.utc).isoformat(timespec="milliseconds"),
            "sim_now": self._sim_now().isoformat(timespec="seconds") if self._sim_now else None,
            "level": level,
            "event": event,
        }
        line.update({k: v for k, v in fields.items() if v is not None})
        self._stream.write(json.dumps(line, default=str) + "\n")
        self._stream.flush()

    def info(self, event: str, **fields: Any) -> None:
        self.log("INFO", event, **fields)

    def warning(self, event: str, **fields: Any) -> None:
        self.log("WARNING", event, **fields)

    def error(self, event: str, **fields: Any) -> None:
        self.log("ERROR", event, **fields)
