"""Exact 18-table catalog and column whitelist for P2 NL2SQL & context retrieval.

Aligned with 开发与协作指南.md v1.2 §7.1 plus `rt_rule_config.updated_at` required by
the existing Role C contract test (`SELECT rule_id, updated_at FROM rt_rule_config`).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class TableCatalogEntry:
    """Metadata and whitelisted columns for one of the 18 serving tables/views."""

    name: str
    chinese_label: str
    key_columns: tuple[str, ...]
    columns: frozenset[str]
    metric_notes: str
    keywords: tuple[str, ...] = ()


_ENTRIES: tuple[TableCatalogEntry, ...] = (
    TableCatalogEntry(
        name="dim_grid",
        chinese_label="网格空间维表（500m×500m）",
        key_columns=("grid_id",),
        columns=frozenset({"grid_id", "district", "street", "lng", "lat", "big_grid_id"}),
        metric_notes="全市28,110个网格空间主数据，含行政区(district)、街道(street)、中心经纬度(lng, lat)和大网格编号(big_grid_id)。",
        keywords=("网格", "行政区", "区", "街道", "经纬度", "空间", "分布", "位置", "地图"),
    ),
    TableCatalogEntry(
        name="dim_pile_info",
        chinese_label="充电桩设备维表",
        key_columns=("pile_id",),
        columns=frozenset(
            {"pile_id", "station_id", "grid_id", "pile_type", "rated_power_kw", "status", "operator", "build_year"}
        ),
        metric_notes="全量充电桩明细与额定功率(rated_power_kw)、状态(status)、运营商(operator)、建成年份(build_year)。",
        keywords=("充电桩", "桩数", "额定功率", "容量", "运营商", "建成年份", "桩型", "设备", "状态"),
    ),
    TableCatalogEntry(
        name="dim_station_info",
        chinese_label="充电站维表",
        key_columns=("station_id",),
        columns=frozenset({"station_id", "grid_id", "operator", "v2g_capable", "pile_count", "total_power_kw"}),
        metric_notes="充电站级别维表，含V2G能力标志(v2g_capable)、站内桩数(pile_count)和总装机功率(total_power_kw)。",
        keywords=("充电站", "站点", "v2g", "运营商", "装机", "功率"),
    ),
    TableCatalogEntry(
        name="dim_grid_pile_profile",
        chinese_label="网格桩型画像维表",
        key_columns=("grid_id", "pile_type"),
        columns=frozenset({"grid_id", "pile_type", "pile_count", "swap_station"}),
        metric_notes="按网格与桩型聚合的桩数分布，含换电站标记(swap_station)；有桩网格按 pile_count > 0 去重统计。",
        keywords=("有桩网格", "有桩格", "桩型", "换电", "画像"),
    ),
    TableCatalogEntry(
        name="dws_panel",
        chinese_label="有桩网格15分钟车-桩-网面板表",
        key_columns=("date", "slot", "grid_id"),
        columns=frozenset(
            {
                "date",
                "slot",
                "grid_id",
                "charge_load_kw",
                "station_load_kw",
                "pv_gen_kw",
                "veh_count",
                "charging_veh_count",
                "pile_occupied",
                "capacity_kw",
                "missing_power",
                "missing_vehicle",
                "missing_pile",
                "dirty",
            }
        ),
        metric_notes="15分钟粒度(slot 1..96, 18:00=73)面板：网侧充电负荷(charge_load_kw)、站负荷(station_load_kw)、光伏(pv_gen_kw)、车流(veh_count)、充电车(charging_veh_count)、占用桩数、容量及缺测标记。",
        keywords=("分时", "时段", "slot", "15分钟", "负荷", "功率", "光伏", "车辆", "充电车", "缺测", "故障", "18点", "17点", "曲线"),
    ),
    TableCatalogEntry(
        name="ads_kpi",
        chinese_label="全市日度KPI汇总表",
        key_columns=("date",),
        columns=frozenset({"date", "energy_kwh", "peak_load_kw", "peak_slot", "load_ratio", "capacity_kw", "pile_count"}),
        metric_notes="全市每日核心指标：日充电量(energy_kwh)、日峰值负荷(peak_load_kw)、峰值时段(peak_slot)、日均负载率(load_ratio)、总容量(capacity_kw)、总桩数(pile_count)。",
        keywords=("全市", "日", "充电量", "电量", "峰值", "最高", "负载率", "kpi", "总", "上海"),
    ),
    TableCatalogEntry(
        name="ads_district_supply",
        chinese_label="行政区日度供需汇总表",
        key_columns=("date", "district"),
        columns=frozenset({"date", "district", "energy_kwh", "pile_count", "capacity_kw", "load_ratio"}),
        metric_notes="16个行政区日度充电量(energy_kwh)、桩数(pile_count)、额定容量(capacity_kw)和日均负载率(load_ratio)。",
        keywords=("区", "行政区", "浦东", "杨浦", "黄浦", "徐汇", "长宁", "静安", "普陀", "虹口", "闵行", "宝山", "嘉定", "金山", "松江", "青浦", "奉贤", "崇明", "排名", "对比"),
    ),
    TableCatalogEntry(
        name="ads_street_daily",
        chinese_label="街道日度供需汇总表",
        key_columns=("date", "district", "street"),
        columns=frozenset({"date", "district", "street", "energy_kwh", "pile_count", "capacity_kw", "load_ratio"}),
        metric_notes="226个街道日度充电量(energy_kwh)、桩数(pile_count)、容量(capacity_kw)与日均负载率(load_ratio)。",
        keywords=("街道", "镇", "长海路", "日充电量", "排名", "前十"),
    ),
    TableCatalogEntry(
        name="ads_grid_heatmap",
        chinese_label="网格日度热力与指标汇总表",
        key_columns=("date", "grid_id"),
        columns=frozenset(
            {
                "date",
                "grid_id",
                "energy_kwh",
                "avg_charge_load_kw",
                "load_ratio",
                "avg_veh_count",
                "avg_charging_veh_count",
                "pile_count",
                "capacity_kw",
                "valid_slots",
            }
        ),
        metric_notes="网格日度聚合：电量(energy_kwh)、日均负荷(avg_charge_load_kw)、日均负载率(load_ratio)、日均车辆与充电车数、桩数、容量、有效时段数(valid_slots)。",
        keywords=("网格", "热力", "日均负荷", "负载率", "有效时段", "超过"),
    ),
    TableCatalogEntry(
        name="ads_grid_gap",
        chinese_label="网格供需缺口与闲置评估表",
        key_columns=("date", "grid_id"),
        columns=frozenset(
            {"date", "grid_id", "gap_score", "idle_score", "demand_score", "supply_score", "pressure_score"}
        ),
        metric_notes="供需缺口得分(gap_score=0.45D+0.25(100-S)+0.30P)、闲置得分(idle_score)、需求/供给/压力分项得分。",
        keywords=("缺口", "扩容", "选址", "闲置", "供需", "压力", "需求", "供给"),
    ),
    TableCatalogEntry(
        name="ads_pile_structure",
        chinese_label="桩型结构双口径统计表",
        key_columns=("date", "group_key"),
        columns=frozenset({"date", "group_key", "pile_count", "capacity_kw", "count_share", "capacity_share"}),
        metric_notes="按 ac/dc/v2g/unlimited 分组统计桩数、容量及各自占比(count_share, capacity_share)。",
        keywords=("桩型", "结构", "直流", "交流", "快充", "慢充", "占比", "v2g"),
    ),
    TableCatalogEntry(
        name="ads_quality",
        chinese_label="数据质量与缺测审计表",
        key_columns=("date", "metric_key"),
        columns=frozenset(
            {"date", "metric_key", "numerator", "denominator", "metric_value", "unit", "source_table", "note"}
        ),
        metric_notes="缺测率审计口径表，含分子(numerator)、分母(denominator)、指标值(metric_value)、来源表与备注。",
        keywords=("缺测", "质量", "异常", "分母", "分子", "完整率", "审计"),
    ),
    TableCatalogEntry(
        name="rt_grid_15min",
        chinese_label="实时15分钟网格监控表",
        key_columns=("grid_id", "window_start"),
        columns=frozenset(
            {
                "grid_id",
                "window_start",
                "window_end",
                "charge_load_kw",
                "veh_count",
                "charging_veh_count",
                "online_pile_count",
                "missing_power",
                "missing_vehicle",
                "updated_at",
            }
        ),
        metric_notes="实时流式15分钟窗口聚合结果，含窗口起止(window_start, window_end)、在线桩数(online_pile_count)与更新时间(updated_at)。",
        keywords=("实时", "最新", "窗口", "在线桩", "断流", "差多少"),
    ),
    TableCatalogEntry(
        name="rt_alert",
        chinese_label="实时告警记录表",
        key_columns=("alert_id",),
        columns=frozenset(
            {"alert_id", "rule_id", "window_start", "window_end", "grid_id", "level", "value", "threshold", "state", "created_at"}
        ),
        metric_notes="实时告警明细，含规则ID(rule_id)、级别(level)、实测值(value)、阈值(threshold)和状态(state)。",
        keywords=("告警", "报警", "预警", "实时告警", "超限"),
    ),
    TableCatalogEntry(
        name="rt_rule_config",
        chinese_label="实时告警规则配置表",
        key_columns=("rule_id",),
        columns=frozenset(
            {"rule_id", "threshold", "unit", "level", "enabled", "adjustable", "description", "updated_at"}
        ),
        metric_notes="实时规则阈值配置表(R-OVERLOAD, R-CITY-PEAK, R-MISSING等)，含更新时间(updated_at)。",
        keywords=("规则", "阈值", "配置"),
    ),
    TableCatalogEntry(
        name="ads_forecast",
        chinese_label="网格分时负荷预测表",
        key_columns=("grid_id", "data_date", "slot"),
        columns=frozenset(
            {
                "grid_id",
                "data_date",
                "slot",
                "p96",
                "time_idx",
                "horizon",
                "charge_load",
                "pv_gen",
                "station_load",
                "predicted_charging_veh_count",
                "actual_kw",
                "baseline_kw",
                "model_name",
                "issued_at",
                "placeholder",
            }
        ),
        metric_notes="单网格预测输出(charge_load为预测功率kW, predicted_charging_veh_count为预测充电车数)，含发布时间与占位标识(placeholder)。",
        keywords=("预测", "未来", "下一时段", "过载", "排队", "风险", "预警"),
    ),
    TableCatalogEntry(
        name="ads_forecast_series",
        chinese_label="预测曲线与置信区间表",
        key_columns=("date", "slot", "model_name"),
        columns=frozenset(
            {
                "date",
                "slot",
                "model_name",
                "actual_kw",
                "predicted_kw",
                "baseline_kw",
                "lower_kw",
                "upper_kw",
                "valid_count",
                "band_method",
                "placeholder",
            }
        ),
        metric_notes="全市分时预测曲线与P05-P95误差带(lower_kw, upper_kw)及实际对照(actual_kw)。",
        keywords=("预测曲线", "误差带", "置信区间", "预测对比"),
    ),
    TableCatalogEntry(
        name="ads_forecast_metrics",
        chinese_label="预测模型评估指标表",
        key_columns=("date", "model_name", "evaluation_scope"),
        columns=frozenset(
            {
                "date",
                "model_name",
                "evaluation_scope",
                "wape",
                "mae_kw",
                "rmse_kw",
                "baseline_wape",
                "valid_count",
                "placeholder",
            }
        ),
        metric_notes="预测模型精度评估：WAPE、MAE、RMSE、基线WAPE与有效样本数(valid_count)。",
        keywords=("预测误差", "wape", "mae", "rmse", "精度", "模型评估", "基线"),
    ),
)

TABLE_CATALOG: dict[str, TableCatalogEntry] = {entry.name: entry for entry in _ENTRIES}
TABLE_COLUMNS: dict[str, frozenset[str]] = {entry.name: entry.columns for entry in _ENTRIES}
WHITELIST_TABLES: frozenset[str] = frozenset(TABLE_CATALOG.keys())

__all__ = [
    "TABLE_CATALOG",
    "TABLE_COLUMNS",
    "TableCatalogEntry",
    "WHITELIST_TABLES",
]
