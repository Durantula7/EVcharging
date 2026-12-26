"""Thread-safe in-memory parameterized TTL cache utility.

Owned by: Shared Base (A / B / C co-maintained).
NOTE: history/realtime read endpoints are currently NOT wired to this cache, so
`health.data.cache_entries` stays 0. CACHE_TTL_HISTORY_SEC / CACHE_TTL_REALTIME_SEC
are reserved settings until endpoint-level caching (and invalidation) is enabled.
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any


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
