"""Forecast dashboard endpoints: /api/v1/forecast/* (Owned by Role C, 8 ops per v1.2 §10.5)."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Query

from app.schemas.common import AlertAckRequest, MapMode, RuleUpdateRequest, ScopeType

router = APIRouter(prefix="/forecast", tags=["forecast"])


def _not_implemented(endpoint: str) -> None:
    raise HTTPException(
        status_code=501,
        detail=f"{endpoint} 尚未实现（归属 Role C，详见《开发与协作指南.md》v1.2 §10.5）",
    )


@router.get("/overview")
def get_forecast_overview(
    date: str = Query(..., description="发布基准日 YYYY-MM-DD"),
    slot: int = Query(default=72, ge=1, le=96),
    scope: ScopeType = Query(default="city"),
    id: str | None = Query(default=None),
) -> dict:
    _not_implemented(f"GET /api/v1/forecast/overview (date={date}, slot={slot}, scope={scope}, id={id})")


@router.get("/series")
def get_forecast_series(
    date: str = Query(...),
    scope: ScopeType = Query(default="city"),
    id: str | None = Query(default=None),
    from_slot: int = Query(default=1, ge=1, le=96),
    to_slot: int = Query(default=96, ge=1, le=96),
) -> dict:
    _not_implemented(
        f"GET /api/v1/forecast/series (date={date}, scope={scope}, id={id}, from_slot={from_slot}, to_slot={to_slot})"
    )


@router.get("/heatmap")
def get_forecast_heatmap(
    date: str = Query(..., description="预测目标日 YYYY-MM-DD"),
    target_slot: int = Query(..., ge=1, le=96),
    metric: str = Query(default="predicted_charge_load_kw"),
    mode: MapMode = Query(default="grid"),
    zoom: float | None = Query(default=None, gt=0),
    bbox: str | None = Query(default=None),
    limit: int = Query(default=28110, ge=1, le=28110),
) -> dict:
    _not_implemented(
        f"GET /api/v1/forecast/heatmap (date={date}, target_slot={target_slot}, metric={metric}, mode={mode}, zoom={zoom}, bbox={bbox}, limit={limit})"
    )


@router.get("/grid/{grid_id}")
def get_forecast_grid_detail(
    grid_id: str,
    date: str = Query(..., description="预测目标日 YYYY-MM-DD"),
    target_slot: int = Query(..., ge=1, le=96),
) -> dict:
    _not_implemented(f"GET /api/v1/forecast/grid/{grid_id} (date={date}, target_slot={target_slot})")


@router.get("/alerts")
def get_forecast_alerts(
    date: str = Query(..., description="首个目标日 YYYY-MM-DD"),
    from_slot: int = Query(default=73, ge=1, le=96),
    horizon: int = Query(default=4, ge=1, le=4),
    scope: ScopeType = Query(default="city"),
    id: str | None = Query(default=None),
    state: Literal["open", "acknowledged", "all"] = Query(default="all"),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict:
    _not_implemented(
        f"GET /api/v1/forecast/alerts (date={date}, from_slot={from_slot}, horizon={horizon}, scope={scope}, id={id}, state={state}, limit={limit})"
    )


@router.post("/alerts/{alert_id}/ack")
def ack_forecast_alert(alert_id: str, payload: AlertAckRequest) -> dict:
    _not_implemented(f"POST /api/v1/forecast/alerts/{alert_id}/ack (by={payload.acknowledged_by})")


@router.get("/rules")
def get_forecast_rules() -> dict:
    _not_implemented("GET /api/v1/forecast/rules")


@router.put("/rules/{rule_id}")
def update_forecast_rule(
    rule_id: str,
    payload: RuleUpdateRequest,
    date: str = Query(default="2026-09-07"),
    slot: int = Query(default=72, ge=1, le=96),
) -> dict:
    normalized = rule_id.upper()
    if normalized not in ("F-OVERLOAD", "F-QUEUE"):
        raise HTTPException(status_code=404, detail=f"未知预测规则：{rule_id}（支持 F-OVERLOAD / F-QUEUE）")
    if not (0.0 < payload.threshold <= 1.0):
        raise HTTPException(status_code=422, detail="预测规则阈值须满足 0 < threshold <= 1")
    _not_implemented(
        f"PUT /api/v1/forecast/rules/{rule_id} (threshold={payload.threshold}, enabled={payload.enabled}, date={date}, slot={slot})"
    )
