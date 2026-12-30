"""P4 backtest, same-issue lookahead, and persisted warnings."""
from datetime import date as Date
from typing import Annotated, Literal

import pymysql
from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.schemas.common import AlertAckRequest, MapMode, Meta, RuleUpdateRequest, ScopeType
from app.services.forecast.service import DATE, ForecastQuery, instant

router = APIRouter(prefix="/forecast", tags=["forecast"])
Slot = Annotated[int, Query(ge=1, le=96)]
Horizon = Annotated[int, Query(ge=1, le=4)]


def get_query(request: Request, experiment: Literal["rolling", "blind"] = "rolling"):
    if request.method == "POST":
        experiment = "blind" if request.path_params["alert_id"].split(".")[1:2] == ["1"] else "rolling"
    try:
        with ForecastQuery(experiment, write=request.method in ("POST", "PUT")) as query:
            if request.method == "GET" and not request.url.path.endswith("/rules"):
                # Pin before even the first series/calibration read.
                _ = query.metrics
            yield query
    except (pymysql.MySQLError, OSError) as exc:
        raise HTTPException(503, "预测数据不可用，请检查 MySQL 并运行 scripts/forecast/train.py") from exc


Service = Annotated[ForecastQuery, Depends(get_query)]


def response(data, table="ads_forecast", stamp=None, partial=False, service=None):
    if service is not None:
        service.verify_batch()
    return {"meta": Meta(source="cpw_app." + table, data_time=stamp, status="partial" if partial else "ok",
                         batch_id=service.metrics.get("batch_id") if service else None,
                         experiment=("blind" if service.blind else "rolling") if service else None),
            "data": data}


@router.get("/overview")
def get_forecast_overview(service: Service, date: Date, slot: Slot = 72,
                          scope: ScopeType = "city", id: str | None = None):
    data = service.overview(str(date), slot, scope, id)
    stamp = instant(DATE, 1) if service.blind else instant(str(date), slot)
    return response(data, "ads_forecast_metrics", stamp.isoformat(),
                    any(w["quality"] != "ok" for w in data["warnings"]), service)


@router.get("/series")
def get_forecast_series(service: Service, date: Date, scope: ScopeType = "city", id: str | None = None,
                        from_slot: Slot = 1, to_slot: Slot = 96):
    data = service.series(str(date), scope, id, from_slot, to_slot)
    return response(data, "ads_forecast_series" if scope == "city" else "ads_forecast",
                    instant(str(date), to_slot).isoformat(), any(p["quality"] != "ok" for p in data["points"]), service)


@router.get("/heatmap")
def get_forecast_heatmap(service: Service, date: Date, target_slot: Slot, horizon: Horizon = 1,
                         metric: str = "predicted_charge_load_kw", mode: MapMode = "grid",
                         zoom: float | None = Query(default=None, gt=0), bbox: str | None = None,
                         limit: int = Query(default=28110, ge=1, le=28110)):
    result = service.heatmap(str(date), target_slot, horizon, metric, mode, bbox, limit)
    return response(result, stamp=instant(str(date), target_slot).isoformat(), service=service)


@router.get("/grid/{grid_id}")
def get_forecast_grid_detail(service: Service, grid_id: str, date: Date, target_slot: Slot, horizon: Horizon = 1):
    row = next(service.cells(str(date), target_slot, horizon, "grid", grid_id), None)
    if not row:
        raise HTTPException(404, "该日期或网格无预测结果")
    return response(row, stamp=row["issued_at"], service=service)


@router.get("/alerts")
def get_forecast_alerts(service: Service, date: Date, from_slot: Slot = 73, horizon: Horizon = 4,
                        scope: ScopeType = "city", id: str | None = None,
                        state: Literal["open", "acknowledged", "all"] = "all",
                        target_slot: int | None = Query(default=None, ge=1, le=96),
                        limit: int = Query(default=50, ge=1, le=200)):
    data = service.alerts(str(date), from_slot, horizon, scope, id, state, limit, target_slot)
    return response(data, stamp=instant(str(date), from_slot).isoformat(), service=service)


@router.post("/alerts/{alert_id}/ack")
def ack_forecast_alert(service: Service, alert_id: str, payload: AlertAckRequest):
    return response(service.acknowledge(alert_id, payload.acknowledged_by), "forecast_ack")


@router.get("/rules")
def get_forecast_rules(service: Service):
    return response({"rules": list(service.rules.values())}, "forecast_rules")


@router.put("/rules/{rule_id}")
def update_forecast_rule(service: Service, rule_id: str, payload: RuleUpdateRequest,
                         date: Date = Date.fromisoformat(DATE), slot: Slot = 72):
    return response(service.update_rule(rule_id.upper(), payload.threshold, payload.enabled), "forecast_rules")
