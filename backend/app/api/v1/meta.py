"""Metric catalog endpoint: GET /api/v1/meta/metrics (Owned by Role B, v1.2 §10.3)."""

from __future__ import annotations

from fastapi import APIRouter, Request

from app.schemas.common import (
    ApiResponse,
    Meta,
    MetricDefinition,
    MetricsCatalogData,
    new_request_id,
)

router = APIRouter(prefix="/meta", tags=["meta"])

HISTORY_DAILY_METRICS: tuple[str, ...] = (
    "energy_kwh",
    "avg_charge_load_kw",
    "load_ratio",
    "avg_veh_count",
    "avg_charging_veh_count",
    "pile_count",
)

HISTORY_SLOT_METRICS: tuple[str, ...] = (
    "charge_load_kw",
    "load_ratio",
    "veh_count",
    "charging_veh_count",
    "station_load_kw",
    "pv_gen_kw",
)

REALTIME_METRICS: tuple[str, ...] = (
    "charge_load_kw",
    "veh_count",
    "charging_veh_count",
    "load_ratio",
    "online_pile_count",
)

FORECAST_METRICS: tuple[str, ...] = (
    "predicted_charge_load_kw",
    "predicted_load_ratio",
    "predicted_charging_veh_count",
)

METRIC_DEFINITIONS: tuple[MetricDefinition, ...] = (
    MetricDefinition(key="energy_kwh", label="日充电量", unit="kWh", description="全天各时段功率乘 0.25h 求和"),
    MetricDefinition(key="avg_charge_load_kw", label="日均充电功率", unit="kW", description="全天累计功率除 96 或日电量除 24"),
    MetricDefinition(key="charge_load_kw", label="充电负荷", unit="kW", description="15 分钟窗口平均充电功率"),
    MetricDefinition(key="load_ratio", label="负载率", unit="ratio", description="充电功率除以额定装机容量（0-1 比值，可大于 1）"),
    MetricDefinition(key="avg_veh_count", label="日均车流", unit="辆", description="有效时段平均到达车辆数"),
    MetricDefinition(key="avg_charging_veh_count", label="日均充电车", unit="辆", description="有效时段平均充电车辆数"),
    MetricDefinition(key="veh_count", label="车流量", unit="辆", description="15 分钟窗口到达车辆合计"),
    MetricDefinition(key="charging_veh_count", label="充电车辆数", unit="辆", description="15 分钟窗口充电车辆合计"),
    MetricDefinition(key="pile_count", label="充电桩数", unit="根", description="静态额定充电桩总数"),
    MetricDefinition(key="online_pile_count", label="在线桩数", unit="根", description="实时窗口桩侧上报总桩数末值之和"),
    MetricDefinition(key="station_load_kw", label="台区总负荷", unit="kW", description="台区基础负荷与充电负荷之和"),
    MetricDefinition(key="pv_gen_kw", label="光伏出力", unit="kW", description="15 分钟窗口分布式光伏发电功率"),
    MetricDefinition(key="predicted_charge_load_kw", label="预测充电负荷", unit="kW", description="目标时段预测充电功率（非负截断）"),
    MetricDefinition(key="predicted_load_ratio", label="预测负载率", unit="ratio", description="预测功率除以额定容量"),
    MetricDefinition(key="predicted_charging_veh_count", label="预测充电车数", unit="辆", description="目标时段预测充电车辆数"),
)


@router.get("/metrics", response_model=ApiResponse[MetricsCatalogData])
def get_metrics_catalog(request: Request) -> ApiResponse[MetricsCatalogData]:
    """Return authoritative metric enums and definitions shared by A, B, and C."""
    rid = getattr(request.state, "request_id", None) or new_request_id()
    return ApiResponse(
        meta=Meta(
            request_id=rid,
            status="ok",
            source="evcharging-api.meta",
            mode="real",
            stale=False,
            placeholder=False,
        ),
        data=MetricsCatalogData(
            history_daily=list(HISTORY_DAILY_METRICS),
            history_slot=list(HISTORY_SLOT_METRICS),
            realtime=list(REALTIME_METRICS),
            forecast=list(FORECAST_METRICS),
            definitions=list(METRIC_DEFINITIONS),
        ),
    )
