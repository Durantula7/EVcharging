"""Common Pydantic response & error envelopes aligned with 开发与协作指南.md v1.2 §10.2.

Owned by: Role B.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Generic, Literal, TypeVar

from pydantic import BaseModel, Field

T = TypeVar("T")

SHANGHAI_TZ = timezone(timedelta(hours=8))

MetaStatus = Literal["ok", "partial", "unavailable", "stale"]
MetaMode = Literal["real", "replay", "mock", "placeholder"]
QualityFlag = Literal["ok", "partial", "missing", "undefined"]
ScopeType = Literal["city", "district", "street", "grid"]
MapMode = Literal["grid", "district"]


def shanghai_now_iso() -> str:
    return datetime.now(SHANGHAI_TZ).replace(microsecond=0).isoformat()


def new_request_id() -> str:
    return f"req_{uuid.uuid4().hex[:12]}"


class Meta(BaseModel):
    """Unified Section 10.2 response metadata envelope."""

    request_id: str = Field(default_factory=new_request_id)
    status: MetaStatus = "ok"
    source: str = Field(..., description="Origin table or service, e.g. cpw_app.ads_kpi")
    mode: MetaMode = "real"
    data_time: str | None = Field(default_factory=shanghai_now_iso)
    generated_at: str = Field(default_factory=shanghai_now_iso)
    stale: bool = False
    stream_state: Literal["waiting", "running", "review", "stale", "completed"] | None = None
    run_id: str | None = None
    batch_id: str | None = None
    experiment: Literal["rolling", "blind"] | None = None
    placeholder: bool = False


class ErrorDetail(BaseModel):
    """Structured error body defined in Section 10.2."""

    code: str
    message: str
    request_id: str
    retryable: bool = False


class ErrorEnvelope(BaseModel):
    """Top-level error wrapper: `{\"error\": {...}}`."""

    error: ErrorDetail


class ApiResponse(BaseModel, Generic[T]):
    """Top-level success wrapper: `{\"meta\": {...}, \"data\": ...}`."""

    meta: Meta
    data: T


class SourceProbe(BaseModel):
    """Single dependency probe entry returned by GET /api/v1/health."""

    name: str
    connected: bool
    mode: MetaMode
    detail: str


class HealthData(BaseModel):
    """Payload returned by GET /api/v1/health (Section 10.3)."""

    status: Literal["ok", "degraded"]
    service: str = "evcharging-api"
    version: str = "1.2.0"
    run_mode: str
    realtime_source_mode: str
    forecast_mode: str
    llm_enabled: bool
    hbase_enabled: bool
    raw_data_available: bool
    cache_entries: int
    sources: list[SourceProbe]
    server_time: str = Field(default_factory=shanghai_now_iso)


class MetricDefinition(BaseModel):
    key: str
    label: str
    unit: str
    description: str


class MetricsCatalogData(BaseModel):
    """Payload returned by GET /api/v1/meta/metrics (Section 10.3)."""

    history_daily: list[str]
    history_slot: list[str]
    realtime: list[str]
    forecast: list[str]
    definitions: list[MetricDefinition]


class AlertAckRequest(BaseModel):
    """Request body for POST /api/v1/{realtime,forecast}/alerts/{alert_id}/ack."""

    acknowledged_by: str = Field(default="operator", min_length=1, max_length=64)


class RuleUpdateRequest(BaseModel):
    """Request body for PUT /api/v1/{realtime,forecast}/rules/{rule_id}."""

    threshold: float
    enabled: bool | None = None
