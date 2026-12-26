"""Forecast domain response schemas (Owned by Role C, aligned with v1.2 §10.5)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

from app.schemas.common import QualityFlag

ForecastRisk = Literal["overload", "queue", "normal", "missing"]


class ForecastWarningSlot(BaseModel):
    target_date: str
    target_slot: int
    risk: ForecastRisk
    quality: QualityFlag = "ok"
    model_name: str
    placeholder: bool = False


class ForecastMetricsSummary(BaseModel):
    wape: float | None = None
    mae_kw: float | None = None
    rmse_kw: float | None = None
    baseline_wape: float | None = None
    valid_count: int = 0


class ForecastSeriesPoint(BaseModel):
    slot: int
    actual_kw: float | None = None
    predicted_kw: float | None = None
    lower_kw: float | None = None
    upper_kw: float | None = None
    quality: QualityFlag = "ok"


class ForecastGridDetailData(BaseModel):
    grid_id: str
    lng: float
    lat: float
    district: str
    street: str
    date: str
    target_slot: int
    issued_at: str
    model_name: str
    placeholder: bool = False
    predicted_charge_load_kw: float | None = None
    capacity_kw: float | None = None
    predicted_charging_veh_count: float | None = None
    pile_count: int | None = None
    overload_threshold: float = 0.9
    queue_threshold: float = 0.8
    risk: ForecastRisk
    quality: QualityFlag = "ok"
