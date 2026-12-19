"""Cache the readiness probe so /health/ready does not query on every check."""

from __future__ import annotations

import threading
import time

TTL_SECONDS = 30.0
_lock = threading.Lock()
_until = 0.0
_ok = False


def get_ready() -> bool | None:
    with _lock:
        if time.monotonic() < _until:
            return _ok
        return None


def store_ready(ok: bool) -> None:
    global _until, _ok
    with _lock:
        _ok = bool(ok)
        _until = time.monotonic() + TTL_SECONDS


def clear_ready() -> None:
    global _until, _ok
    with _lock:
        _until = 0.0
        _ok = False
