"""Forecast query, evaluation metrics, and 4-slot warning service (Owned by Role C).

3-4 day scope: serves placeholder or existing inference outputs without retraining Swin-MoE,
explicitly preserving `placeholder=True` when serving placeholder data.
"""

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


def evaluate_grid_warning(
    pred_load_kw: float | None,
    capacity_kw: float,
    pred_chg_veh: float | None,
    pile_cnt: int,
    thresholds: WarningThreshold | None = None,
) -> WarningLevel:
    """Classify a single piled grid forecast cell into overload / queue / normal / missing."""
    if pred_load_kw is None or not math.isfinite(pred_load_kw):
        return "missing"

    t = thresholds or WarningThreshold()
    if capacity_kw > 0 and pred_load_kw > capacity_kw * t.overload_ratio:
        return "overload"
    if (
        pred_chg_veh is not None
        and math.isfinite(pred_chg_veh)
        and pile_cnt > 0
        and pred_chg_veh > pile_cnt * t.queue_ratio
    ):
        return "queue"
    return "normal"


class ForecastService:
    """Service layer owned by Role C bridging forecast tables/placeholders and `/api/v1/forecast/*`."""

    def __init__(self, thresholds: WarningThreshold | None = None) -> None:
        self.thresholds = thresholds or WarningThreshold()

    def get_overview(self, date: str = "2026-09-07", slot: int | None = None) -> dict:
        raise NotImplementedError(
            f"ForecastService.get_overview is owned by Role C (date={date}, slot={slot})."
        )


__all__ = [
    "ForecastService",
    "WarningLevel",
    "WarningThreshold",
    "compute_metrics",
    "evaluate_grid_warning",
]
