"""Thread-safe in-memory parameterized TTL cache utility.

Owned by: Shared Base (A / B / C co-maintained).
History reads and completed realtime windows use this cache; live connection/stale
metadata is never cached. Writes (alert ack / rule updates) invalidate the realtime
namespace so dashboards never serve stale alert/rule state.
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable, TypeVar

T = TypeVar("T")


class TTLCache:
    """Simple process-local TTL cache keyed by namespace and normalized query params."""

    def __init__(self) -> None:
        self._store: dict[str, tuple[float, Any]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def make_key(namespace: str, **params: Any) -> str:
        serialized = json.dumps(params, sort_keys=True, ensure_ascii=False, default=str)
        return f"{namespace}:{serialized}"

    def get(self, key: str) -> Any | None:
        now = time.monotonic()
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None
            expires_at, value = entry
            if now >= expires_at:
                del self._store[key]
                return None
            return value

    def set(self, key: str, value: Any, ttl_sec: float) -> None:
        if ttl_sec <= 0:
            return
        expires_at = time.monotonic() + ttl_sec
        with self._lock:
            self._store[key] = (expires_at, value)

    def delete_prefix(self, prefix: str) -> int:
        with self._lock:
            victims = [key for key in self._store if key.startswith(prefix)]
            for key in victims:
                del self._store[key]
            return len(victims)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()

    @property
    def size(self) -> int:
        now = time.monotonic()
        with self._lock:
            expired = [k for k, (exp, _) in self._store.items() if now >= exp]
            for k in expired:
                del self._store[k]
            return len(self._store)


app_cache = TTLCache()


def cached_call(namespace: str, params: dict[str, Any], ttl_sec: float, loader: Callable[[], T]) -> T:
    """Return a cached value or compute and store it under a normalized parameter key."""
    if ttl_sec <= 0:
        return loader()
    key = app_cache.make_key(namespace, **params)
    hit = app_cache.get(key)
    if hit is not None:
        return hit
    value = loader()
    if value is not None:
        app_cache.set(key, value, ttl_sec)
    return value


def invalidate_namespace(namespace: str) -> int:
    """Invalidate every cache entry in a namespace (keys are ``namespace:json``)."""
    return app_cache.delete_prefix(f"{namespace}:")
