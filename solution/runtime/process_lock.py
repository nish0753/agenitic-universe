"""POSIX process lock for the single dispatcher process."""
from __future__ import annotations

import fcntl
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


class ProcessLocked(RuntimeError):
    """Another dispatcher process owns the lock file."""


@contextmanager
def process_lock(path: Path | str) -> Iterator[None]:
    lock_path = Path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ProcessLocked(f"dispatcher already running (lock: {lock_path})") from exc
        yield
    finally:
        os.close(fd)
