"""History dashboard endpoints: /api/v1/history/* (Owned by Role B, 9 ops per v1.2 §10.3)."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Query

from app.schemas.common import MapMode, ScopeType

router = APIRouter(prefix="/history", tags=["history"])


def _not_implemented(endpoint: str) -> None:
    raise HTTPException(
        status_code=501,
        detail=f"{endpoint} 尚未接入真实数据源（归属 Role B，详见《开发与协作指南.md》v1.2 §10.3）",
    )


@router.get("/overview")
def get_history_overview(
    date: str = Query(..., description="业务日期 YYYY-MM-DD"),
    district: str | None = Query(default=None),
    slot: int = Query(default=0, ge=0, le=96),
) -> dict:
    _not_implemented(f"GET /api/v1/history/overview (date={date}, district={district}, slot={slot})")


@router.get("/heatmap")
def get_history_heatmap(
    date: str = Query(...),
    metric: str = Query(...),
    slot: int = Query(default=0, ge=0, le=96),
    mode: MapMode = Query(default="grid"),
    zoom: float | None = Query(default=None, gt=0),
    bbox: str | None = Query(default=None, description="min_lng,min_lat,max_lng,max_lat"),
    limit: int = Query(default=28110, ge=1, le=28110),
) -> dict:
    _not_implemented(
        f"GET /api/v1/history/heatmap (date={date}, slot={slot}, metric={metric}, mode={mode}, zoom={zoom}, bbox={bbox}, limit={limit})"
    )


@router.get("/rankings")
def get_history_rankings(
    date: str = Query(...),
    kind: Literal["district", "street"] = Query(...),
    district: str | None = Query(default=None),
    metric: Literal["energy_kwh", "pile_count"] = Query(default="energy_kwh"),
    limit: int | None = Query(default=None, ge=1, le=50),
) -> dict:
    effective_limit = limit if limit is not None else (16 if kind == "district" else 10)
    _not_implemented(
        f"GET /api/v1/history/rankings (date={date}, kind={kind}, district={district}, metric={metric}, limit={effective_limit})"
    )


@router.get("/daily-trend")
def get_history_daily_trend(
    from_date: str = Query(...),
    to_date: str = Query(...),
    scope: ScopeType = Query(default="city"),
    id: str | None = Query(default=None),
) -> dict:
    _not_implemented(
        f"GET /api/v1/history/daily-trend (from_date={from_date}, to_date={to_date}, scope={scope}, id={id})"
    )


@router.get("/pile-structure")
def get_history_pile_structure(date: str = Query(...)) -> dict:
    _not_implemented(f"GET /api/v1/history/pile-structure (date={date})")


@router.get("/supply")
def get_history_supply(
    date: str = Query(...),
    kind: Literal["gap", "idle"] = Query(...),
    limit: int = Query(default=50, ge=1, le=50),
) -> dict:
    _not_implemented(f"GET /api/v1/history/supply (date={date}, kind={kind}, limit={limit})")


@router.get("/timeseries")
def get_history_timeseries(
    date: str = Query(...),
    metric: str = Query(...),
    scope: ScopeType = Query(default="city"),
    id: str | None = Query(default=None),
) -> dict:
    _not_implemented(
        f"GET /api/v1/history/timeseries (date={date}, scope={scope}, id={id}, metric={metric})"
    )


@router.get("/grid/{grid_id}")
def get_history_grid_detail(
    grid_id: str,
    date: str = Query(...),
    slot: int = Query(default=0, ge=0, le=96),
) -> dict:
    _not_implemented(f"GET /api/v1/history/grid/{grid_id} (date={date}, slot={slot})")


@router.get("/quality")
def get_history_quality(date: str = Query(default="2026-09-07")) -> dict:
    _not_implemented(f"GET /api/v1/history/quality (date={date})")
