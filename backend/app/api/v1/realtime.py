"""Realtime dashboard endpoints: /api/v1/realtime/* (Role B, v1.2 §10.4, 7 operations)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Callable, Literal

from fastapi import APIRouter, HTTPException, Query, Request

from app.cache import app_cache, invalidate_namespace
from app.config import get_settings
from app.schemas.common import (
    AlertAckRequest,
    ApiResponse,
    MapMode,
    Meta,
    RuleUpdateRequest,
    ScopeType,
    new_request_id,
    shanghai_now_iso,
)
from app.services.realtime import RealtimeService
from app.services.realtime.alert_publisher import publish_api_events

router = APIRouter(prefix="/realtime", tags=["realtime"])


def _write_service() -> RealtimeService:
    """RealtimeService for API writes: ack/rules publish their events to cpw-alert (best-effort)."""
    return RealtimeService(alert_sink=publish_api_events)


def _run(fn: Callable[[], Any]) -> Any:
    try:
        return fn()
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        try:
            import pymysql

            if isinstance(exc, pymysql.err.MySQLError):
                raise HTTPException(status_code=503, detail="MySQL 数据源不可用，请确认数据库已启动") from exc
        except HTTPException:
            raise
        except Exception:  # noqa: BLE001
            pass
        raise HTTPException(status_code=503, detail="数据源不可用") from exc


def _wrap(
    request: Request, data: Any, source: str, *, connection: dict[str, Any] | None = None,
    data_time: str | None = None, mode: str = "replay",
) -> ApiResponse[Any]:
    """Wrap a realtime response.

    Per v1.2 §10.1, realtime metrics come from course data replayed through the real
    Kafka/Flink pipeline, so meta.mode is ``replay`` with a ``kafka-flink.*`` source
    (rule configuration endpoints pass mode="real"). When a stream ``connection`` is
    supplied, meta.stale/meta.status reflect the live heartbeat state.
    """
    rid = getattr(request.state, "request_id", None) or new_request_id()
    state = (connection or {}).get("state", "running")
    stale = state == "stale"
    meta_status = "stale" if stale else "ok"
    return ApiResponse(
        meta=Meta(
            request_id=rid,
            status=meta_status,
            source=source,
            mode=mode,
            data_time=data_time or (connection or {}).get("last_update") or shanghai_now_iso(),
            placeholder=False,
            stale=stale,
            stream_state=state if connection else None,
            run_id=(connection or {}).get("run_id"),
        ),
        data=data,
    )


def _is_final_window(data: dict[str, Any]) -> bool:
    window = data.get("window")
    return isinstance(window, dict) and window.get("phase") == "final"


def _cached_view(key: str) -> dict[str, Any] | None:
    cached = app_cache.get(key) if key else None
    if cached is None:
        return None
    if "live_state" in cached.get("connection", {}):
        selected = datetime.fromisoformat(cached["window"]["start"]).replace(tzinfo=None)
        conn = _run(lambda: RealtimeService().get_connection_state(selected))[0]
    else:
        conn = _run(lambda: RealtimeService().get_connection_state())[0]
    # Only legacy immutable snapshots are cacheable. A replay may rewrite the
    # same date and slot, including a late vehicle-side or pile-side update.
    if conn.get("run_id") or conn["state"] == "waiting":
        return None
    return {**cached, "connection": conn}


@router.get("/overview")
def get_realtime_overview(
    request: Request,
    date: str | None = Query(default=None),
    slot: int | None = Query(default=None, ge=1, le=96),
    scope: ScopeType = Query(default="city"),
    id: str | None = Query(default=None),
) -> ApiResponse[Any]:
    # Only explicit completed windows are immutable enough to cache; latest/provisional
    # requests always hit the database so new windows and stale transitions are immediate.
    use_cache = bool(date and slot)
    cache_key = (
        app_cache.make_key("realtime:overview", date=date, slot=slot, scope=scope, id=id)
        if use_cache
        else ""
    )
    data = _cached_view(cache_key)
    if data is None:
        data = _run(lambda: RealtimeService().get_overview(date, slot, scope, id))
        if use_cache and _is_final_window(data) and not data["connection"].get("run_id"):
            app_cache.set(cache_key, data, get_settings().cache_ttl_realtime_sec)
    return _wrap(request, data, "kafka-flink.rt_grid_15min", connection=data.get("connection"))


@router.get("/heatmap")
def get_realtime_heatmap(
    request: Request,
    date: str | None = Query(default=None),
    slot: int | None = Query(default=None, ge=1, le=96),
    metric: str = Query(default="charge_load_kw"),
    mode: MapMode = Query(default="grid"),
    zoom: float | None = Query(default=None, gt=0),
    bbox: str | None = Query(default=None),
    limit: int = Query(default=28110, ge=1, le=28110),
) -> ApiResponse[Any]:
    use_cache = bool(date and slot)
    cache_key = (
        app_cache.make_key(
            "realtime:heatmap",
            date=date,
            slot=slot,
            metric=metric,
            mode=mode,
            zoom=zoom,
            bbox=bbox,
            limit=limit,
        )
        if use_cache
        else ""
    )
    data = _cached_view(cache_key)
    if data is None:
        data = _run(lambda: RealtimeService().get_heatmap(date, slot, metric, mode, zoom, bbox, limit))
        if use_cache and _is_final_window(data) and not data["connection"].get("run_id"):
            app_cache.set(cache_key, data, get_settings().cache_ttl_realtime_sec)
    return _wrap(request, data, "kafka-flink.rt_grid_15min", connection=data.get("connection"))


@router.get("/timeseries")
def get_realtime_timeseries(
    request: Request,
    metric: str = Query(default="charge_load_kw"),
    limit: int = Query(default=12, ge=1, le=96),
    scope: ScopeType = Query(default="city"),
    id: str | None = Query(default=None),
) -> ApiResponse[Any]:
    svc = RealtimeService()
    data = _run(lambda: svc.get_timeseries(metric, limit, scope, id))
    conn = data["connection"]
    return _wrap(request, data, "kafka-flink.rt_grid_15min", connection=conn)


@router.get("/alerts")
def get_realtime_alerts(
    request: Request,
    date: str | None = Query(default=None),
    slot: int | None = Query(default=None, ge=1, le=96),
    scope: ScopeType = Query(default="city"),
    id: str | None = Query(default=None),
    state: Literal["open", "acknowledged", "all"] = Query(default="all"),
    limit: int = Query(default=50, ge=1, le=200),
) -> ApiResponse[Any]:
    svc = RealtimeService()
    data = _run(lambda: svc.get_alerts(date, slot, scope, id, state, limit))
    conn = data["connection"]
    return _wrap(request, data, "kafka-flink.rt_alert", connection=conn)


@router.post("/alerts/{alert_id}/ack")
def ack_realtime_alert(request: Request, alert_id: str, payload: AlertAckRequest) -> ApiResponse[Any]:
    data = _run(lambda: _write_service().ack_alert(alert_id, payload.acknowledged_by))
    invalidate_namespace("realtime")
    return _wrap(request, data, "kafka-flink.rt_alert")


@router.get("/rules")
def get_realtime_rules(request: Request) -> ApiResponse[Any]:
    data = _run(lambda: RealtimeService().get_rules())
    return _wrap(request, data, "mysql.rt_rule_config", mode="real")


@router.put("/rules/{rule_id}")
def update_realtime_rule(
    request: Request,
    rule_id: str,
    payload: RuleUpdateRequest,
    date: str | None = Query(default=None),
    slot: int | None = Query(default=None, ge=1, le=96),
) -> ApiResponse[Any]:
    data = _run(lambda: _write_service().update_rule(rule_id, payload.threshold, payload.enabled, date, slot))
    invalidate_namespace("realtime")
    return _wrap(request, data, "mysql.rt_rule_config", mode="real")
