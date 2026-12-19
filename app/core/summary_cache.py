"""Per-user read payloads. Short TTL, cleared on writes."""

from __future__ import annotations

import threading
import time

TTL_SECONDS = 45.0
_lock = threading.Lock()
_rows: dict[tuple, tuple[float, object]] = {}


def cache_key(user_id: int, path: str, query: str) -> tuple:
    return (int(user_id), path, query or "")


def get_summary(user_id: int, path: str, query: str):
    now = time.monotonic()
    key = cache_key(user_id, path, query)
    with _lock:
        row = _rows.get(key)
        if not row:
            return None
        expires, payload = row
        if expires <= now:
            _rows.pop(key, None)
            return None
        return payload


def store_summary(user_id: int, path: str, query: str, payload) -> None:
    with _lock:
        _rows[cache_key(user_id, path, query)] = (time.monotonic() + TTL_SECONDS, payload)


def invalidate_summaries() -> None:
    with _lock:
        _rows.clear()
