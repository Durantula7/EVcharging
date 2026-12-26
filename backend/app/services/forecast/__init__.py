"""P4 forecast query, confidence band, and warning recomputation service (Role B)."""

from __future__ import annotations

from training.warning_engine import WarningThreshold


class ForecastService:
    """Service layer owned by Role B bridging `ads_forecast*` tables and `/api/forecast*` routes."""

    def __init__(self, thresholds: WarningThreshold | None = None) -> None:
        self.thresholds = thresholds or WarningThreshold()

    def get_forecast_summary(self, data_date: str = "2026-09-07") -> dict:
        raise NotImplementedError(
            f"ForecastService.get_forecast_summary is owned by Role B (data_date={data_date})."
        )
