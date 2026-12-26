"""Realtime dashboard endpoints: /api/v1/realtime/* (Owned by Role B, 7 ops per v1.2 §10.4)."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Query

from app.schemas.common import AlertAckRequest, MapMode, RuleUpdateRequest, ScopeType

router = APIRouter(prefix="/realtime", tags=["realtime"])


def _not_implemented(endpoint: str) -> None:
    raise HTTPException(
        status_code=501,
        detail=f"{endpoint} 尚未接入实时源（归属 Role B，详见《开发与协作指南.md》v1.2 §10.4）",
    )


def _validate_window_selector(date: str | None, slot: int | None) -> None:
    if slot is not None and not date:
        raise HTTPException(status_code=422, detail="指定 slot 时必须同时提供 date")


@router.get("/overview")
def get_realtime_overview(
    date: str | None = Query(default=None),
    slot: int | None = Query(default=None, ge=1, le=96),
    scope: ScopeType = Query(default="city"),
    id: str | None = Query(default=None),
) -> dict:
    _validate_window_selector(date, slot)
    _not_implemented(f"GET /api/v1/realtime/overview (date={date}, slot={slot}, scope={scope}, id={id})")


@router.get("/heatmap")
def get_realtime_heatmap(
    date: str | None = Query(default=None),
    slot: int | None = Query(default=None, ge=1, le=96),
    metric: str = Query(default="charge_load_kw"),
    mode: MapMode = Query(default="grid"),
    zoom: float | None = Query(default=None, gt=0),
    bbox: str | None = Query(default=None),
    limit: int = Query(default=28110, ge=1, le=28110),
) -> dict:
    _validate_window_selector(date, slot)
    _not_implemented(
        f"GET /api/v1/realtime/heatmap (date={date}, slot={slot}, metric={metric}, mode={mode}, zoom={zoom}, bbox={bbox}, limit={limit})"
    )


@router.get("/timeseries")
def get_realtime_timeseries(
    metric: str = Query(default="charge_load_kw"),
    limit: int = Query(default=12, ge=1, le=96),
    scope: ScopeType = Query(default="city"),
    id: str | None = Query(default=None),
) -> dict:
    _not_implemented(f"GET /api/v1/realtime/timeseries (metric={metric}, limit={limit}, scope={scope}, id={id})")


@router.get("/alerts")
def get_realtime_alerts(
    date: str | None = Query(default=None),
    slot: int | None = Query(default=None, ge=1, le=96),
    scope: ScopeType = Query(default="city"),
    id: str | None = Query(default=None),
    state: Literal["open", "acknowledged", "all"] = Query(default="all"),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict:
    _validate_window_selector(date, slot)
    _not_implemented(
        f"GET /api/v1/realtime/alerts (date={date}, slot={slot}, scope={scope}, id={id}, state={state}, limit={limit})"
    )


@router.post("/alerts/{alert_id}/ack")
def ack_realtime_alert(alert_id: str, payload: AlertAckRequest) -> dict:
    _not_implemented(f"POST /api/v1/realtime/alerts/{alert_id}/ack (by={payload.acknowledged_by})")


@router.get("/rules")
def get_realtime_rules() -> dict:
    _not_implemented("GET /api/v1/realtime/rules")


@router.put("/rules/{rule_id}")
def update_realtime_rule(
    rule_id: str,
    payload: RuleUpdateRequest,
    date: str | None = Query(default=None),
    slot: int | None = Query(default=None, ge=1, le=96),
) -> dict:
    _validate_window_selector(date, slot)
    normalized = rule_id.upper()
    if normalized == "R-OVERLOAD":
        raise HTTPException(status_code=422, detail="安全限制：p0 级规则 R-OVERLOAD 固定不可修改或关闭")
    if normalized == "R-MISSING" and not (0.0 < payload.threshold <= 1.0):
        raise HTTPException(status_code=422, detail="R-MISSING 阈值须位于 (0, 1] 区间")
    if normalized in ("R-CITY-PEAK", "R-CITY_PEAK") and payload.threshold <= 0.0:
        raise HTTPException(status_code=422, detail="R-CITY-PEAK 阈值必须大于 0")
    _not_implemented(
        f"PUT /api/v1/realtime/rules/{rule_id} (threshold={payload.threshold}, enabled={payload.enabled}, date={date}, slot={slot})"
    )
