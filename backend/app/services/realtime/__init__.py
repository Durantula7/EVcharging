"""P3 realtime stream aggregation, stale detection, and rule service package (Shared Base)."""

from __future__ import annotations

from typing import Literal

StreamStatus = Literal["running", "stale", "waiting"]


def classify_stream_status(age_sec: float | None, stale_threshold_sec: float = 8.0) -> StreamStatus:
    """Unified service-layer stale semantic: <=8s running, >8s stale, None waiting."""
    if age_sec is None:
        return "waiting"
    return "running" if age_sec <= stale_threshold_sec else "stale"
