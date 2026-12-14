"""Ping the public health URL so a free host does not sleep while this process is up."""

import asyncio
import logging
import os
import random
from datetime import timedelta
from urllib.error import URLError
from urllib.request import urlopen

from app.config import settings
from app.core.time import now_utc

logger = logging.getLogger(__name__)
_lock_fd: int | None = None
_last_summary = None
_successes = 0
_failures = 0


def public_health_url() -> str:
    base = (os.environ.get("KEEPALIVE_URL") or os.environ.get("RENDER_EXTERNAL_URL") or settings.keepalive_url or "").strip().rstrip("/")
    if not base or "localhost" in base or "127.0.0.1" in base:
        return ""
    return base if base.endswith("/health") else f"{base}/health"


def interval_seconds() -> int:
    raw = os.environ.get("KEEPALIVE_INTERVAL_MINUTES") or str(settings.keepalive_interval_minutes)
    try:
        minutes = int(raw)
    except ValueError:
        minutes = 10
    minutes = min(14, max(5, minutes))
    return minutes * 60


def _lock_path() -> str:
    return os.environ.get("KEEPALIVE_LOCK", "/tmp/vectorise-keepalive.lock")


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _acquire_once() -> bool:
    global _lock_fd
    path = _lock_path()
    try:
        _lock_fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(_lock_fd, str(os.getpid()).encode())
        return True
    except FileExistsError:
        try:
            with open(path, encoding="ascii") as handle:
                holder = int(handle.read().strip() or "0")
        except (OSError, ValueError):
            holder = 0
        if _pid_alive(holder):
            return False
        try:
            os.remove(path)
        except OSError:
            return False
        return _acquire_once()
    except OSError:
        return True


def _release() -> None:
    global _lock_fd
    if _lock_fd is None:
        return
    os.close(_lock_fd)
    _lock_fd = None
    try:
        os.remove(_lock_path())
    except OSError:
        pass


def _ping(url: str) -> None:
    with urlopen(url, timeout=8) as response:
        response.read(64)


async def keepalive_loop() -> None:
    global _last_summary, _successes, _failures
    if not settings.keepalive_on:
        return
    if not _acquire_once():
        logger.info("Keep-awake is already running in another process")
        return
    try:
        while True:
            wait = interval_seconds() + random.randint(0, 45)
            await asyncio.sleep(wait)
            url = public_health_url()
            if not url:
                continue
            try:
                await asyncio.to_thread(_ping, url)
                _successes += 1
            except (URLError, TimeoutError, OSError):
                _failures += 1
            now = now_utc()
            if _last_summary is None or now - _last_summary >= timedelta(hours=1):
                logger.info("Keep-awake summary successes=%s failures=%s", _successes, _failures)
                _last_summary = now
                _successes = 0
                _failures = 0
    finally:
        _release()
