"""Short-lived authenticated user cache. Invalidated on role or permission change."""

from __future__ import annotations

import threading
import time

from app.models.user import User

TTL_SECONDS = 45.0
_lock = threading.Lock()
_users: dict[str, tuple[float, dict]] = {}


def _key(email: str) -> str:
    return str(email or "").strip().lower()


def snapshot_user(user: User) -> dict:
    return {column.name: getattr(user, column.name) for column in User.__table__.columns}


def user_from_snapshot(data: dict) -> User:
    user = User()
    for key, value in data.items():
        setattr(user, key, value)
    return user


def get_cached_user(email: str, token_version: int) -> User | None:
    now = time.monotonic()
    with _lock:
        row = _users.get(_key(email))
        if not row:
            return None
        expires, data = row
        if expires <= now:
            _users.pop(_key(email), None)
            return None
        if int(data.get("token_version") or 0) != int(token_version):
            return None
        if not data.get("is_active"):
            return None
        return user_from_snapshot(dict(data))


def store_user(user: User) -> None:
    with _lock:
        _users[_key(user.email)] = (time.monotonic() + TTL_SECONDS, snapshot_user(user))


def invalidate_user(email: str | None = None, user_id: int | None = None) -> None:
    with _lock:
        if email:
            _users.pop(_key(email), None)
        if user_id is not None:
            for key, (_expires, data) in list(_users.items()):
                if data.get("id") == user_id:
                    _users.pop(key, None)
        if email is None and user_id is None:
            _users.clear()


def clear_auth_cache() -> None:
    invalidate_user()
