"""P4 early warning rule engine & confidence band helpers (Role B / P4).

Default rules from course specification (adjustable via runtime config):
- Overload risk (red):   pred_load_kw > capacity_kw * 0.9
- Queue risk (amber):    pred_chg_veh > pile_cnt * 0.8
- Missing (grey):        pred_load_kw is None (never fall back silently to stale values)
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

WarningLevel = Literal["overload", "queue", "normal", "missing"]


@dataclass(frozen=True)
class WarningThreshold:
    """Configurable overload and queue thresholds for 4-slot lookahead warnings."""

    overload_ratio: float = 0.9
    queue_ratio: float = 0.8


def evaluate_grid_warning(
    pred_load_kw: float | None,
    capacity_kw: float,
    pred_chg_veh: float | None,
    pile_cnt: int,
    thresholds: WarningThreshold | None = None,
) -> WarningLevel:
    """Classify a single piled grid forecast cell into overload / queue / normal / missing."""
    if pred_load_kw is None:
        return "missing"

    t = thresholds or WarningThreshold()
    if capacity_kw > 0 and pred_load_kw > capacity_kw * t.overload_ratio:
        return "overload"
    if pred_chg_veh is not None and pile_cnt > 0 and pred_chg_veh > pile_cnt * t.queue_ratio:
        return "queue"
    return "normal"
