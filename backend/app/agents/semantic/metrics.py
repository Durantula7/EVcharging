"""Controlled semantic metric registry for P2 NL2SQL (Owned by Role C).

Every ratio metric expression MUST guard against zero division with `NULLIF(..., 0)`
so SQL execution never emits NaN/Inf.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# Spatial additivity (MetricDef.additive) does not authorize summing repeated
# snapshots or kW readings over time. Count metrics here denote visits.
SNAPSHOT_METRICS = frozenset({"pile_count", "capacity_kw", "piled_grid_count"})
TIME_ADDITIVE = frozenset({"veh_count", "charging_veh_count", "energy_kwh"})
TRAFFIC_METRICS = frozenset({"veh_count", "charging_veh_count"})
DAILY_TRAFFIC_METRICS = frozenset({"avg_veh_count", "avg_charging_veh_count"})
ALL_GRID_TRAFFIC_UNAVAILABLE = (
    "现有分时车流数据只覆盖有桩网格，无法核算包含无桩网格的全量车流。可查询全网格日均车流榜。"
)


def requires_all_grid_traffic(text: str) -> bool:
    """A full-population flow total cannot be inferred from per-grid daily means."""
    if not re.search(r"车流|车辆|车次|充电车|veh_count", text):
        return False
    scope = re.sub(r"[\s,，]", "", text)
    scope = re.sub(r"(?:不含|不包括|不包含|排除|剔除)(?:所有)?无桩(?:网格|格)?", "", scope)
    if not re.search(r"无桩|没有充电桩|全(?:部|量)?网格|所有网格|28110个?(?:网格|格)", scope):
        return False
    # Each grid has its own daily snapshot, including grids without charging assets.
    daily_grid = re.search(r"日均|日平均|平均每日|avg_(?:charging_)?veh_count", scope)
    return not daily_grid or bool(re.search(r"分时|时段|累计|合计|总量|实时", scope))


def panel_observation(field: str) -> str:
    """Select a measurement and its own flag from the controlled panel, independently of other sides."""
    flag = "missing_vehicle" if field in TRAFFIC_METRICS else "missing_power"
    return f"CASE WHEN {flag} = 0 THEN {field} END"

PANEL_MISSING_COUNT = "SUM(CASE WHEN missing_power = 0 AND charge_load_kw IS NOT NULL THEN 0 ELSE 1 END)"
_PANEL_MISSING_RATE = PANEL_MISSING_COUNT + " * 1.0 / NULLIF(COUNT(*), 0)"
_PANEL_LOAD_RATIO = (
    "SUM(CASE WHEN missing_power = 0 THEN charge_load_kw END)"
    " / NULLIF(SUM(CASE WHEN missing_power = 0 AND charge_load_kw IS NOT NULL THEN capacity_kw END), 0)"
)


@dataclass(frozen=True)
class MetricDef:
    """Definition of a single controlled business metric and its table-level SQL expressions."""

    key: str
    label: str
    unit: str
    additive: bool
    ratio_display: bool
    formula: str
    table_exprs: dict[str, str]
    agg_table_exprs: dict[str, str] = field(default_factory=dict)


METRIC_REGISTRY: dict[str, MetricDef] = {
    "pile_count": MetricDef(
        key="pile_count",
        label="充电桩数",
        unit="根",
        additive=True,
        ratio_display=False,
        formula="COUNT(*) on dim_pile_info or SUM(pile_count)",
        table_exprs={
            "dim_pile_info": "COUNT(*)",
            "dim_grid_pile_profile": "SUM(pile_count)",
            "dim_station_info": "SUM(pile_count)",
            "ads_kpi": "pile_count",
            "ads_district_supply": "pile_count",
            "ads_street_daily": "pile_count",
            "ads_grid_heatmap": "pile_count",
            "ads_pile_structure": "pile_count",
        },
        agg_table_exprs={
            "dim_pile_info": "COUNT(*)",
            "dim_grid_pile_profile": "SUM(pile_count)",
            "dim_station_info": "SUM(pile_count)",
            "ads_kpi": "SUM(pile_count)",
            "ads_district_supply": "SUM(pile_count)",
            "ads_street_daily": "SUM(pile_count)",
            "ads_grid_heatmap": "SUM(pile_count)",
            "ads_pile_structure": "SUM(pile_count)",
        },
    ),
    "piled_grid_count": MetricDef(
        key="piled_grid_count",
        label="有桩网格数",
        unit="个",
        additive=False,
        ratio_display=False,
        formula="COUNT(DISTINCT grid_id) WHERE pile_count > 0",
        table_exprs={
            "dim_grid_pile_profile": "COUNT(DISTINCT grid_id)",
            "dws_panel": "COUNT(DISTINCT grid_id)",
            "ads_grid_heatmap": "COUNT(DISTINCT grid_id)",
        },
        agg_table_exprs={
            "dim_grid_pile_profile": "COUNT(DISTINCT grid_id)",
            "dws_panel": "COUNT(DISTINCT grid_id)",
            "ads_grid_heatmap": "COUNT(DISTINCT grid_id)",
        },
    ),
    "grid_count": MetricDef(
        key="grid_count",
        label="网格数",
        unit="个",
        additive=False,
        ratio_display=False,
        formula="COUNT(DISTINCT grid_id)",
        table_exprs={
            "dim_grid": "COUNT(DISTINCT grid_id)",
            "dim_grid_pile_profile": "COUNT(DISTINCT grid_id)",
            "ads_grid_heatmap": "COUNT(DISTINCT grid_id)",
            "ads_grid_gap": "COUNT(DISTINCT grid_id)",
            "dws_panel": "COUNT(DISTINCT grid_id)",
        },
        agg_table_exprs={
            "dim_grid": "COUNT(DISTINCT grid_id)",
            "dim_grid_pile_profile": "COUNT(DISTINCT grid_id)",
            "ads_grid_heatmap": "COUNT(DISTINCT grid_id)",
            "ads_grid_gap": "COUNT(DISTINCT grid_id)",
            "dws_panel": "COUNT(DISTINCT grid_id)",
        },
    ),
    "capacity_kw": MetricDef(
        key="capacity_kw",
        label="额定总容量",
        unit="kW",
        additive=True,
        ratio_display=False,
        formula="SUM(rated_power_kw) or capacity_kw",
        table_exprs={
            "dim_pile_info": "SUM(rated_power_kw)",
            "dim_station_info": "SUM(total_power_kw)",
            "dws_panel": "SUM(capacity_kw)",
            "ads_kpi": "capacity_kw",
            "ads_district_supply": "capacity_kw",
            "ads_street_daily": "capacity_kw",
            "ads_grid_heatmap": "capacity_kw",
            "ads_pile_structure": "capacity_kw",
        },
        agg_table_exprs={
            "dim_pile_info": "SUM(rated_power_kw)",
            "dim_station_info": "SUM(total_power_kw)",
            "dws_panel": "SUM(capacity_kw)",
            "ads_kpi": "SUM(capacity_kw)",
            "ads_district_supply": "SUM(capacity_kw)",
            "ads_street_daily": "SUM(capacity_kw)",
            "ads_grid_heatmap": "SUM(capacity_kw)",
            "ads_pile_structure": "SUM(capacity_kw)",
        },
    ),
    "energy_kwh": MetricDef(
        key="energy_kwh",
        label="充电量",
        unit="kWh",
        additive=True,
        ratio_display=False,
        formula="SUM(charge_load_kw) * 0.25",
        table_exprs={
            "ads_kpi": "energy_kwh",
            "ads_district_supply": "energy_kwh",
            "ads_street_daily": "energy_kwh",
            "ads_grid_heatmap": "CASE WHEN valid_slots > 0 THEN energy_kwh END",
            "dws_panel": "SUM(charge_load_kw) * 0.25",
        },
        agg_table_exprs={
            "ads_kpi": "SUM(energy_kwh)",
            "ads_district_supply": "SUM(energy_kwh)",
            "ads_street_daily": "SUM(energy_kwh)",
            "ads_grid_heatmap": "SUM(CASE WHEN valid_slots > 0 THEN energy_kwh END)",
        },
    ),
    "charge_load_kw": MetricDef(
        key="charge_load_kw",
        label="充电负荷",
        unit="kW",
        additive=True,
        ratio_display=False,
        formula="SUM(charge_load_kw)",
        table_exprs={
            "dws_panel": "SUM(charge_load_kw)",
            "rt_grid_15min": "SUM(charge_load_kw)",
            "ads_forecast": "SUM(charge_load)",
        },
    ),
    "avg_charge_load_kw": MetricDef(
        key="avg_charge_load_kw",
        label="日均充电负荷",
        unit="kW",
        additive=False,
        ratio_display=False,
        formula="SUM(energy_kwh) / (24 × 有效日期数)",
        table_exprs={
            "ads_grid_heatmap": "CASE WHEN valid_slots > 0 THEN avg_charge_load_kw END",
            "ads_kpi": "energy_kwh / 24.0",
            "ads_district_supply": "energy_kwh / 24.0",
            "ads_street_daily": "energy_kwh / 24.0",
            "dws_panel": "AVG(charge_load_kw)",
        },
        agg_table_exprs={
            "ads_grid_heatmap": "SUM(CASE WHEN valid_slots > 0 THEN avg_charge_load_kw END)"
                                " / NULLIF(COUNT(DISTINCT CASE WHEN valid_slots > 0 THEN date END), 0)",
            **{table: "SUM(energy_kwh) / NULLIF(24.0 * COUNT(DISTINCT CASE WHEN energy_kwh IS NOT NULL THEN date END), 0)"
               for table in ("ads_kpi", "ads_district_supply", "ads_street_daily")},
        },
    ),
    "peak_load_kw": MetricDef(
        key="peak_load_kw",
        label="峰值负荷",
        unit="kW",
        additive=False,
        ratio_display=False,
        formula="MAX(slot_total_charge_load_kw)",
        table_exprs={
            "ads_kpi": "peak_load_kw",
            "dws_panel": "SUM(charge_load_kw)",
        },
        agg_table_exprs={
            "ads_kpi": "MAX(peak_load_kw)",
        },
    ),
    "load_ratio": MetricDef(
        key="load_ratio",
        label="负载率",
        unit="ratio",
        additive=False,
        ratio_display=True,
        formula="SUM(charge_load_kw) / NULLIF(SUM(capacity_kw), 0)",
        table_exprs={
            "ads_kpi": "load_ratio",
            "ads_district_supply": "load_ratio",
            "ads_street_daily": "load_ratio",
            "ads_grid_heatmap": "CASE WHEN valid_slots > 0 THEN load_ratio END",
            "dws_panel": _PANEL_LOAD_RATIO,
        },
        agg_table_exprs={
            "ads_kpi": "SUM(energy_kwh) / 24.0 / NULLIF(SUM(capacity_kw), 0)",
            "ads_district_supply": "SUM(energy_kwh) / 24.0 / NULLIF(SUM(capacity_kw), 0)",
            "ads_street_daily": "SUM(energy_kwh) / 24.0 / NULLIF(SUM(capacity_kw), 0)",
            "ads_grid_heatmap": "SUM(CASE WHEN valid_slots > 0 AND capacity_kw > 0 THEN avg_charge_load_kw END)"
                               " / NULLIF(SUM(CASE WHEN valid_slots > 0 AND capacity_kw > 0 THEN capacity_kw END), 0)",
            "dws_panel": _PANEL_LOAD_RATIO,
        },
    ),
    "veh_count": MetricDef(
        key="veh_count",
        label="车流量",
        unit="辆",
        additive=True,
        ratio_display=False,
        formula="SUM(veh_count)",
        table_exprs={
            "dws_panel": f"SUM({panel_observation('veh_count')})",
            "rt_grid_15min": "SUM(veh_count)",
        },
    ),
    "avg_veh_count": MetricDef(
        key="avg_veh_count",
        label="日均车辆数",
        unit="辆",
        additive=False,
        ratio_display=False,
        formula="AVG(每个有效时段的车流合计)",
        table_exprs={
            "ads_grid_heatmap": "avg_veh_count",
            "dws_panel": f"AVG({panel_observation('veh_count')})",
        },
    ),
    "charging_veh_count": MetricDef(
        key="charging_veh_count",
        label="充电车辆数",
        unit="辆",
        additive=True,
        ratio_display=False,
        formula="SUM(charging_veh_count)",
        table_exprs={
            "dws_panel": f"SUM({panel_observation('charging_veh_count')})",
            "rt_grid_15min": "SUM(charging_veh_count)",
            "ads_forecast": "SUM(predicted_charging_veh_count)",
        },
    ),
    "avg_charging_veh_count": MetricDef(
        key="avg_charging_veh_count",
        label="日均充电车辆数",
        unit="辆",
        additive=False,
        ratio_display=False,
        formula="AVG(每个有效时段的充电车合计)",
        table_exprs={
            "ads_grid_heatmap": "avg_charging_veh_count",
            "dws_panel": f"AVG({panel_observation('charging_veh_count')})",
        },
    ),
    "gap_score": MetricDef(
        key="gap_score",
        label="供需缺口得分",
        unit="score",
        additive=False,
        ratio_display=False,
        formula="0.45*D + 0.25*(100-S) + 0.30*P",
        table_exprs={
            "ads_grid_gap": "gap_score",
        },
        agg_table_exprs={
            "ads_grid_gap": "AVG(gap_score)",
        },
    ),
    "idle_score": MetricDef(
        key="idle_score",
        label="闲置得分",
        unit="score",
        additive=False,
        ratio_display=False,
        formula="100 - P",
        table_exprs={
            "ads_grid_gap": "idle_score",
        },
        agg_table_exprs={
            "ads_grid_gap": "AVG(idle_score)",
        },
    ),
    "missing_rate": MetricDef(
        key="missing_rate",
        label="缺测率",
        unit="ratio",
        additive=False,
        ratio_display=True,
        formula="SUM(numerator) / NULLIF(SUM(denominator), 0)",
        table_exprs={
            "ads_quality": "numerator / NULLIF(denominator, 0)",
            "dws_panel": _PANEL_MISSING_RATE,
        },
        agg_table_exprs={
            "ads_quality": "1.0 * SUM(numerator) / NULLIF(SUM(denominator), 0)",
            "dws_panel": _PANEL_MISSING_RATE,
        },
    ),
}

REQUIRED_METRIC_KEYS: tuple[str, ...] = (
    "pile_count",
    "piled_grid_count",
    "grid_count",
    "capacity_kw",
    "energy_kwh",
    "charge_load_kw",
    "avg_charge_load_kw",
    "peak_load_kw",
    "load_ratio",
    "veh_count",
    "avg_veh_count",
    "charging_veh_count",
    "avg_charging_veh_count",
    "gap_score",
    "idle_score",
    "missing_rate",
)


def metric_capabilities() -> str:
    """Public metric names for the planner, without table names or query expressions."""
    return "、".join(
        f"{metric.key}={metric.label}({'%/比例阈值用小数如0.01代表1%' if metric.ratio_display else metric.unit})"
        for metric in METRIC_REGISTRY.values()
    )


def get_metric(key: str) -> MetricDef | None:
    """Return registered `MetricDef` or `None` if unknown."""
    return METRIC_REGISTRY.get(key)


def get_metric_sql_expr(key: str, table: str, *, aggregated: bool = False) -> str:
    """Resolve the controlled SQL expression for `key` on `table`."""
    metric = METRIC_REGISTRY.get(key)
    if metric is None:
        raise KeyError(f"Unknown metric key: {key!r}")
    if aggregated and table in metric.agg_table_exprs:
        return metric.agg_table_exprs[table]
    if table in metric.table_exprs:
        return metric.table_exprs[table]
    raise KeyError(f"Metric {key!r} has no SQL expression for table {table!r}")


__all__ = [
    "METRIC_REGISTRY",
    "TIME_ADDITIVE",
    "MetricDef",
    "REQUIRED_METRIC_KEYS",
    "metric_capabilities",
    "get_metric",
    "get_metric_sql_expr",
]
