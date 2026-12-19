"""Per-request timing for Server-Timing and slow-request logs."""

import logging
import threading
import time
from contextvars import ContextVar

from sqlalchemy import event
from sqlalchemy.engine import Engine

logger = logging.getLogger("app.timing")

_current: ContextVar[dict | None] = ContextVar("request_timing", default=None)
_installed = False
_lock = threading.Lock()
_pool = {"connects": 0, "checkouts": 0}


def install_query_timing() -> None:
    global _installed
    if _installed:
        return
    _installed = True

    @event.listens_for(Engine, "before_cursor_execute")
    def before_cursor(conn, cursor, statement, parameters, context, executemany):
        stats = _current.get()
        if stats is None:
            return
        context._portal_query_started = time.perf_counter()

    @event.listens_for(Engine, "after_cursor_execute")
    def after_cursor(conn, cursor, statement, parameters, context, executemany):
        stats = _current.get()
        started = getattr(context, "_portal_query_started", None)
        if stats is None or started is None:
            return
        elapsed = (time.perf_counter() - started) * 1000
        with _lock:
            stats["queries"] += 1
            stats["db_ms"] += elapsed
            if elapsed >= stats["slowest_ms"]:
                stats["slowest_ms"] = elapsed
                stats["slowest"] = " ".join(str(statement).split())[:180]

    @event.listens_for(Engine, "connect")
    def on_connect(dbapi_connection, connection_record):
        with _lock:
            _pool["connects"] += 1

    @event.listens_for(Engine, "checkout")
    def on_checkout(dbapi_connection, connection_record, connection_proxy):
        with _lock:
            _pool["checkouts"] += 1


def begin_request() -> dict:
    stats = {"queries": 0, "db_ms": 0.0, "slowest_ms": 0.0, "slowest": "", "serialize_ms": 0.0}
    _current.set(stats)
    return stats


def current_stats() -> dict | None:
    return _current.get()


def pool_counts() -> dict:
    with _lock:
        return dict(_pool)


def end_request() -> None:
    _current.set(None)


def server_timing_header(stats: dict, total_ms: float) -> str:
    return (
        f"total;dur={total_ms:.1f}, "
        f"db;dur={stats['db_ms']:.1f}, "
        f"queries;desc=\"{stats['queries']}\", "
        f"serialize;dur={stats['serialize_ms']:.1f}"
    )


def log_if_slow(method: str, path: str, status: int, stats: dict, total_ms: float) -> None:
    if total_ms < 500:
        return
    logger.warning(
        "slow_request method=%s path=%s status=%s total_ms=%.1f db_ms=%.1f queries=%s serialize_ms=%.1f slowest_ms=%.1f slowest=%s",
        method,
        path,
        status,
        total_ms,
        stats["db_ms"],
        stats["queries"],
        stats["serialize_ms"],
        stats["slowest_ms"],
        stats["slowest"] or "-",
    )
