import time
from typing import Any


class BalanceCache:
    """Short TTL in-memory cache for /api/me/balance (design §4.2)."""

    def __init__(self, ttl_seconds: float = 20.0) -> None:
        self._ttl_seconds = ttl_seconds
        self._store: dict[str, tuple[float, dict[str, Any]]] = {}

    def get(self, user_id: str) -> dict[str, Any] | None:
        entry = self._store.get(user_id)
        if not entry:
            return None
        expires_at, value = entry
        if time.monotonic() >= expires_at:
            self._store.pop(user_id, None)
            return None
        return value

    def set(self, user_id: str, value: dict[str, Any]) -> None:
        if self._ttl_seconds <= 0:
            return
        self._store[user_id] = (time.monotonic() + self._ttl_seconds, value)

    def invalidate(self, user_id: str) -> None:
        self._store.pop(user_id, None)

    def clear(self) -> None:
        self._store.clear()
