"""History domain response schemas (Owned by Role B, aligned with v1.2 §10.3)."""

from __future__ import annotations

from pydantic import BaseModel

from app.schemas.common import QualityFlag


class MetricValue(BaseModel):
    value: float | None
    unit: str
    quality: QualityFlag = "ok"


class KpiCard(BaseModel):
    key: str
    label: str
    value: float | None
    unit: str
    quality: QualityFlag = "ok"
    formula: str
    conversion: str = ""
    source_table: str


class ColorDomain(BaseModel):
    min: float
    max: float
    method: str = "p99_sqrt"


class MapGridPoint(BaseModel):
    grid_id: str
    lng: float
    lat: float
    district: str
    street: str
    value: float | None
    unit: str
    quality: QualityFlag = "ok"
