"""Prediction and configurable risk rules for piled grids."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal

from app.services.forecast.metrics import compute_metrics

WarningLevel = Literal["overload", "queue", "normal", "missing"]


@dataclass(frozen=True)
class WarningThreshold:
    """Configurable overload and queue thresholds for 4-slot lookahead warnings."""

    overload_ratio: float = 0.9
    queue_ratio: float = 0.8
    overload_enabled: bool = True
    queue_enabled: bool = True


def evaluate_grid_warning(
    pred_load_kw: float | None,
    capacity_kw: float,
    pred_chg_veh: float | None,
    pile_cnt: int,
    thresholds: WarningThreshold | None = None,
) -> WarningLevel:
    """Classify a single piled grid forecast cell into overload / queue / normal / missing."""
    t = thresholds or WarningThreshold()
    load_known = pred_load_kw is not None and math.isfinite(pred_load_kw) and bool(capacity_kw and capacity_kw > 0)
    cars_known = pred_chg_veh is not None and math.isfinite(pred_chg_veh) and bool(pile_cnt and pile_cnt > 0)
    if t.overload_enabled and load_known and pred_load_kw > capacity_kw * t.overload_ratio:
        return "overload"
    if t.queue_enabled and cars_known and pred_chg_veh > pile_cnt * t.queue_ratio:
        return "queue"
    if (t.overload_enabled and not load_known) or (t.queue_enabled and not cars_known):
        return "missing"
    if not t.overload_enabled and not t.queue_enabled:
        return "missing"
    return "normal"


class ForecastService:
    """Service layer owned by Role C bridging forecast tables/placeholders and `/api/v1/forecast/*`."""

    def __init__(self, thresholds: WarningThreshold | None = None) -> None:
        self.thresholds = thresholds or WarningThreshold()

    def get_overview(self, date: str = "2026-09-07", slot: int | None = None) -> dict:
        from .service import ForecastQuery

        with ForecastQuery() as query:
            return query.overview(date, slot or 72, thresholds=self.thresholds)


__all__ = [
    "ForecastService",
    "WarningLevel",
    "WarningThreshold",
    "compute_metrics",
    "evaluate_grid_warning",
]
