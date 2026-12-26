"""Common Pydantic response & error schemas shared across all API modules.

Owned by: Shared Base (A / B / C co-maintained).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Generic, TypeVar

from pydantic import BaseModel, Field

T = TypeVar("T")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Meta(BaseModel):
    """Mandatory traceability metadata carried by every API response."""

    data_time: str = Field(default_factory=utc_now_iso, description="Data snapshot timestamp")
    source: str = Field(..., description="Origin table, channel, or service identifier")
    placeholder: bool = Field(
        default=False,
        description="Explicitly true when serving contract-compliant placeholder data",
    )


class ErrorResponse(BaseModel):
    """Unified error body returned by all 4xx/5xx responses."""

    code: str
    message: str
    detail: str | dict | list | None = None


class ApiResponse(BaseModel, Generic[T]):
    """Standard envelope pairing traceability metadata with response payload."""

    meta: Meta
    data: T


class HealthData(BaseModel):
    """Payload returned by GET /api/healthz."""

    status: str = "ok"
    run_mode: str
    realtime_source_mode: str
    forecast_mode: str
    llm_enabled: bool
    hbase_enabled: bool
    raw_data_available: bool
    cache_entries: int
