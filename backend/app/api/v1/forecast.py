"""P4 forecast, error band, metrics, and warning rule routes (Owned by Role B).

Contract reference: docs/api-contract.md
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query

router = APIRouter(prefix="/forecast", tags=["forecast"])


def _not_implemented(endpoint: str) -> None:
    raise HTTPException(
        status_code=501,
        detail=f"{endpoint} is owned by Role B (Model Training & Forecast); implement per docs/api-contract.md.",
    )


@router.get("")
def get_forecast_series(data_date: str = Query(default="2026-09-07"), slot: int = Query(default=72, ge=1, le=96)) -> dict:
    _not_implemented(f"GET /api/forecast (data_date={data_date}, slot={slot})")


@router.get("/metrics")
def get_forecast_metrics() -> dict:
    _not_implemented("GET /api/forecast/metrics")


@router.get("/heatmap")
def get_forecast_heatmap(slot: int = Query(default=72, ge=1, le=96)) -> dict:
    _not_implemented(f"GET /api/forecast/heatmap (slot={slot})")


@router.put("/rules")
def update_forecast_warning_rules() -> dict:
    _not_implemented("PUT /api/forecast/rules")


@router.post("/alerts/{alert_id}/ack")
def ack_forecast_alert(alert_id: str) -> dict:
    _not_implemented(f"POST /api/forecast/alerts/{alert_id}/ack")
