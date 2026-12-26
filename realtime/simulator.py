"""Semantic-equivalent local realtime stream replayer (Shared Base / P3).

When Kafka + Flink cluster is unavailable (`REALTIME_SOURCE_MODE=replay`), this module
replays 15-minute windows from `01-数据/ods/` into MySQL `rt_grid_15min` and `rt_alert`
with `source='flink-replay'`, preserving exact AVG/SUM aggregation semantics and allowing
manual start/stop for 8-second stale-detection verification.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ReplayConfig:
    """Configuration for local semantic-equivalent realtime replay."""

    data_date: str = "20260907"
    start_slot: int = 69
    end_slot: int = 80
    interval_sec: float = 2.0
    source_tag: str = "flink-replay"


def run_replay(config: ReplayConfig) -> None:
    """Entry point placeholder for local realtime replay (to be implemented in Phase 3)."""
    raise NotImplementedError(
        "Local realtime replay is scheduled for Phase 3 (Shared Base). "
        f"Requested config: {config}"
    )
