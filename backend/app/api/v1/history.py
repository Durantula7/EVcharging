"""History dashboard endpoints: /api/v1/history/* (Role B, v1.2 §10.3, 9 operations)."""

from __future__ import annotations

from typing import Any, Callable, Literal

from fastapi import APIRouter, HTTPException, Query, Request

from app.cache import cached_call
from app.config import get_settings
from app.schemas.common import ApiResponse, MapMode, Meta, ScopeType, new_request_id
from app.services.history import HistoryService

router = APIRouter(prefix="/history", tags=["history"])


def _wrap(request: Request, data: Any, source: str, data_time: str) -> ApiResponse[Any]:
    rid = getattr(request.state, "request_id", None) or new_request_id()
    return ApiResponse(
        meta=Meta(
            request_id=rid,
            status="ok",
            source=source,
            mode="real",
            data_time=data_time,
            placeholder=False,
            stale=False,
        ),
        data=data,
    )


def _run(fn: Callable[[], Any]) -> Any:
    try:
        return fn()
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        try:
            import pymysql

            if isinstance(exc, pymysql.err.MySQLError):
                raise HTTPException(status_code=503, detail="MySQL 数据源不可用，请确认数据库已启动并完成 ETL") from exc
        except HTTPException:
            raise
        except Exception:  # noqa: BLE001
            pass
        raise HTTPException(status_code=503, detail="数据源不可用") from exc


def _cached(name: str, params: dict[str, Any], loader: Callable[[], Any]) -> Any:
    """Serve immutable history reads through the process-local TTL cache."""
    ttl = get_settings().cache_ttl_history_sec
    return cached_call(f"history:{name}", params, ttl, lambda: _run(loader))


@router.get("/overview")
def get_history_overview(
    request: Request,
    date: str = Query(..., description="业务日期 YYYY-MM-DD"),
    district: str | None = Query(default=None),
    slot: int = Query(default=0, ge=0, le=96),
) -> ApiResponse[Any]:
    data = _cached(
        "overview",
        {"date": date, "district": district, "slot": slot},
        lambda: HistoryService().get_overview(date, district, slot),
    )
    return _wrap(request, data, "mysql.ads_kpi", f"{date}T23:45:00+08:00")


@router.get("/heatmap")
def get_history_heatmap(
    request: Request,
    date: str = Query(...),
    from_date: str | None = Query(default=None, description="区间起始日期 YYYY-MM-DD（可选，仅 slot=0）"),
    to_date: str | None = Query(default=None, description="区间结束日期 YYYY-MM-DD（可选，仅 slot=0）"),
    metric: str = Query(...),
    slot: int = Query(default=0, ge=0, le=96),
    mode: MapMode = Query(default="grid"),
    zoom: float | None = Query(default=None, gt=0),
    bbox: str | None = Query(default=None, description="min_lng,min_lat,max_lng,max_lat"),
    limit: int = Query(default=28110, ge=1, le=28110),
) -> ApiResponse[Any]:
    data = _cached(
        "heatmap",
        {
            "date": date,
            "from_date": from_date,
            "to_date": to_date,
            "metric": metric,
            "slot": slot,
            "mode": mode,
            "zoom": zoom,
            "bbox": bbox,
            "limit": limit,
        },
        lambda: HistoryService().get_heatmap(
            date, metric, slot, mode, zoom, bbox, limit,
            from_date=from_date, to_date=to_date,
        ),
    )
    source = "mysql.ads_grid_heatmap" if slot == 0 else "mysql.dws_panel"
    anchor_date = to_date or date
    data_time = (
        f"{anchor_date}T23:45:00+08:00" if slot == 0
        else f"{anchor_date}T{_slot_time(slot)}:00+08:00"
    )
    return _wrap(request, data, source, data_time)


@router.get("/rankings")
def get_history_rankings(
    request: Request,
    date: str = Query(...),
    kind: Literal["district", "street"] = Query(...),
    district: str | None = Query(default=None),
    metric: Literal["energy_kwh", "pile_count"] = Query(default="energy_kwh"),
    limit: int | None = Query(default=None, ge=1, le=50),
) -> ApiResponse[Any]:
    effective_limit = limit if limit is not None else (16 if kind == "district" else 10)
    data = _cached(
        "rankings",
        {"date": date, "kind": kind, "district": district, "metric": metric, "limit": effective_limit},
        lambda: HistoryService().get_rankings(date, kind, district, metric, effective_limit),
    )
    source = "mysql.ads_district_supply" if kind == "district" else "mysql.ads_street_daily"
    return _wrap(request, data, source, f"{date}T23:45:00+08:00")


@router.get("/daily-trend")
def get_history_daily_trend(
    request: Request,
    from_date: str = Query(...),
    to_date: str = Query(...),
    scope: ScopeType = Query(default="city"),
    id: str | None = Query(default=None),
) -> ApiResponse[Any]:
    data = _cached(
        "daily-trend",
        {"from_date": from_date, "to_date": to_date, "scope": scope, "id": id},
        lambda: HistoryService().get_daily_trend(from_date, to_date, scope, id),
    )
    return _wrap(request, data, "mysql.ads_kpi", f"{to_date}T23:45:00+08:00")


@router.get("/pile-structure")
def get_history_pile_structure(
    request: Request,
    date: str = Query(...),
) -> ApiResponse[Any]:
    data = _cached(
        "pile-structure",
        {"date": date},
        lambda: HistoryService().get_pile_structure(date),
    )
    return _wrap(request, data, "mysql.ads_pile_structure", f"{date}T23:45:00+08:00")


@router.get("/supply")
def get_history_supply(
    request: Request,
    date: str = Query(...),
    kind: Literal["gap", "idle"] = Query(...),
    limit: int = Query(default=50, ge=1, le=50),
) -> ApiResponse[Any]:
    data = _cached(
        "supply",
        {"date": date, "kind": kind, "limit": limit},
        lambda: HistoryService().get_supply(date, kind, limit),
    )
    return _wrap(request, data, "mysql.ads_grid_gap", f"{date}T23:45:00+08:00")


@router.get("/timeseries")
def get_history_timeseries(
    request: Request,
    date: str = Query(...),
    metric: str = Query(...),
    scope: ScopeType = Query(default="city"),
    id: str | None = Query(default=None),
) -> ApiResponse[Any]:
    data = _cached(
        "timeseries",
        {"date": date, "metric": metric, "scope": scope, "id": id},
        lambda: HistoryService().get_timeseries(date, metric, scope, id),
    )
    return _wrap(request, data, "mysql.dws_panel", f"{date}T23:45:00+08:00")


@router.get("/grid/{grid_id}")
def get_history_grid_detail(
    request: Request,
    grid_id: str,
    date: str = Query(...),
    slot: int = Query(default=0, ge=0, le=96),
) -> ApiResponse[Any]:
    data = _cached(
        "grid",
        {"grid_id": grid_id, "date": date, "slot": slot},
        lambda: HistoryService().get_grid_detail(grid_id, date, slot),
    )
    return _wrap(request, data, "mysql.ads_grid_heatmap", f"{date}T23:45:00+08:00")


@router.get("/quality")
def get_history_quality(
    request: Request,
    date: str = Query(default="2026-09-07"),
) -> ApiResponse[Any]:
    data = _cached(
        "quality",
        {"date": date},
        lambda: HistoryService().get_quality(date),
    )
    return _wrap(request, data, "mysql.ads_quality", f"{date}T23:45:00+08:00")


def _slot_time(slot: int) -> str:
    minutes = (slot - 1) * 15
    return f"{minutes // 60:02d}:{minutes % 60:02d}"
