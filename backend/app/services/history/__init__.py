"""P1 history service (Role B): 9 history endpoints backed by MySQL serving tables.

Aligned with 《开发与协作指南》v1.2 §10.3 and §11.
All queries are parameterized; interval/date/metric inputs are validated against
the fixed w/catalogs before building SQL expressions.
"""

from __future__ import annotations

import math
from datetime import date as date_cls, timedelta
from decimal import Decimal
from typing import Any

import numpy as np
from fastapi import HTTPException

from app.data_sources.mysql_repo import MySQLRepository

AVAILABLE_DATES: tuple[str, ...] = (
    "2026-09-01", "2026-09-02", "2026-09-03", "2026-09-04",
    "2026-09-05", "2026-09-06", "2026-09-07",
)
FAULT_DATE = "2026-09-07"

HISTORY_DAILY_METRICS: dict[str, dict[str, str]] = {
    "energy_kwh": {"unit": "kWh", "label": "日充电量"},
    "avg_charge_load_kw": {"unit": "kW", "label": "日均功率"},
    "load_ratio": {"unit": "ratio", "label": "负载率"},
    "avg_veh_count": {"unit": "辆", "label": "日均车流"},
    "avg_charging_veh_count": {"unit": "辆", "label": "日均充电车"},
    "pile_count": {"unit": "根", "label": "充电桩数"},
}
HISTORY_SLOT_METRICS: dict[str, dict[str, str]] = {
    "charge_load_kw": {"unit": "kW", "label": "充电负荷"},
    "load_ratio": {"unit": "ratio", "label": "负载率"},
    "veh_count": {"unit": "辆", "label": "车辆数"},
    "charging_veh_count": {"unit": "辆", "label": "充电车辆数"},
    "station_load_kw": {"unit": "kW", "label": "台区负荷"},
    "pv_gen_kw": {"unit": "kW", "label": "光伏发电"},
}

PILE_GROUPS: dict[str, list[str]] = {
    "ac": ["ac"],
    "dc": ["dc_30", "dc_60", "dc_120", "dc_250", "dc_480", "dc_1k"],
    "v2g": ["v2g_30", "v2g_60", "v2g_120"],
    "unlimited": ["v2g_inf", "dc_inf"],
}
GROUP_ORDER = ("ac", "dc", "v2g", "unlimited")

QUALITY_LABELS: dict[str, str] = {
    "capacity_kw": "额定容量（全量）",
    "normal_capacity_kw": "正常桩容量",
    "capacity_diff_ratio": "容量双口径差",
    "outage_slot_start": "故障窗口起始 slot",
    "outage_slot_end": "故障窗口结束 slot",
    "outage_missing_rate_all": "故障窗口缺测率（任务书全量口径）",
    "outage_missing_rate_piled": "有桩网格故障窗口缺测率",
    "outage_missing_rate_all_observed": "全网格实际缺测率",
    "negative_pile_rows": "桩侧负功率行数",
    "negative_power_rows": "网侧负负荷行数",
    "vehicle_duplicate_rows": "车侧重复行数",
    "invalid_vehicle_grid_rows": "车侧非法网格行数",
    "pile_balance_error_rows": "桩侧 t≠o+f 行数",
    "aligned_count": "三侧对账匹配格数",
    "median_diff_kw": "桩网对账中位差",
    "over_1kw_count": "差值 >1 kW 格数",
}
QUALITY_KEYS: tuple[str, ...] = tuple(QUALITY_LABELS.keys())


def _num(v: Any) -> float | None:
    if v is None:
        return None
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (np.integer,)):
        return int(v)
    if isinstance(v, (np.floating, float)):
        f = float(v)
        return None if math.isnan(f) or math.isinf(f) else f
    return v


def _time_label(slot: int) -> str:
    minutes = (slot - 1) * 15
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _validate_date(date: str) -> str:
    if date not in AVAILABLE_DATES:
        raise HTTPException(
            status_code=422,
            detail=f"date 非法：{date!r}；可用范围 2026-09-01 ~ 2026-09-07",
        )
    return date


def _day_list(from_date: str, to_date: str) -> list[str]:
    _validate_date(from_date)
    _validate_date(to_date)
    d0 = date_cls.fromisoformat(from_date)
    d1 = date_cls.fromisoformat(to_date)
    if d1 < d0:
        raise HTTPException(status_code=422, detail="from_date 不能晚于 to_date")
    days = []
    cur = d0
    while cur <= d1:
        days.append(cur.isoformat())
        cur += timedelta(days=1)
    if len(days) > 7:
        raise HTTPException(status_code=422, detail="日期区间不能超过 7 天")
    return days


class HistoryService:
    """Service layer for GET /api/v1/history/* (B)."""

    def __init__(self, repo: MySQLRepository | None = None) -> None:
        self.repo = repo or MySQLRepository(readonly=False)

    # ------------------------------------------------------------------ overview
    def get_overview(self, date: str, district: str | None = None, slot: int = 0) -> dict[str, Any]:
        _validate_date(date)
        k = self.repo.fetch_one("SELECT * FROM ads_kpi WHERE date=%s", (date,))
        if not k:
            raise HTTPException(status_code=404, detail=f"{date} 的 KPI 数据不存在，请先执行 ETL")
        energy = _num(k["energy_kwh"])
        peak = _num(k["peak_load_kw"])
        cap = _num(k["capacity_kw"])
        norm_cap = _num(k["normal_capacity_kw"])
        avg_load = _num(k["avg_charge_load_kw"])
        load_ratio = _num(k["load_ratio"])
        peak_ratio = (peak / cap) if (peak is not None and cap) else None
        cap_diff = ((cap - norm_cap) / cap) if (cap and norm_cap is not None) else None

        def item(key: str, label: str, value: Any, unit: str, formula: str, source: str,
                 conversion: str = "", quality: str | None = None) -> dict[str, Any]:
            q = quality
            if q is None:
                q = "ok" if value is not None else "undefined"
            return {
                "key": key, "label": label, "value": value, "unit": unit,
                "quality": q, "formula": formula, "conversion": conversion, "source_table": source,
            }

        fault_day = date == FAULT_DATE
        kpis = [
            item("grid_count", "网格总数", k["grid_count"], "个", "COUNT(*) 全量网格", "cpw_app.dim_grid", ""),
            item("grid_with_pile_count", "有桩网格", k["grid_with_pile_count"], "个",
                 "dim_grid_pile_profile 按网格汇总 pile_count>0 去重", "cpw_app.dim_grid_pile_profile"),
            item("district_count", "行政区数", k["district_count"], "个", "网格主数据去重", "cpw_app.dim_grid"),
            item("street_count", "街道/镇数", k["street_count"], "个", "网格主数据去重", "cpw_app.dim_grid"),
            item("pile_count", "充电桩数", k["pile_count"], "根", "COUNT(dim_pile_info)", "cpw_app.dim_pile_info"),
            item("normal_pile_count", "正常桩数", k["normal_pile_count"], "根", "status='正常' 计数", "cpw_app.dim_pile_info"),
            item("capacity_kw", "额定容量（全量）", cap, "kW", "SUM(rated_power_kw)", "cpw_app.dim_pile_info",
                 "全量桩口径"),
            item("normal_capacity_kw", "正常桩容量", norm_cap, "kW", "SUM(rated_power_kw) WHERE status='正常'",
                 "cpw_app.dim_pile_info", "与全量口径相差 2.83%"),
            item("capacity_diff_ratio", "容量双口径差", cap_diff, "ratio",
                 "(全量容量 - 正常容量) ÷ 全量容量", "cpw_app.ads_kpi"),
            item("energy_kwh", "日充电量", round(energy, 2) if energy is not None else None, "kWh",
                 "SUM(charge_load_kw) × 0.25", "cpw_app.ads_kpi", "15 分钟 = 0.25 小时"),
            item("avg_charge_load_kw", "日均功率", round(avg_load, 2) if avg_load is not None else None, "kW",
                 "已观测日电量 ÷ 24（等价 Σcharge_load ÷ 96）", "cpw_app.ads_kpi",
                 "部分缺测按已观测电量折算"),
            item("load_ratio", "全市日均负载率", load_ratio, "ratio", "日均功率 ÷ 全量额定容量", "cpw_app.ads_kpi",
                 "接口存比值，页面显示百分比"),
            item("peak_load_kw", "峰值负荷", round(peak, 1) if peak is not None else None, "kW",
                 "MAX_slot(Σ_all_grids charge_load_kw)", "cpw_app.ads_kpi", "全 28,110 网格同时段求和"),
            item("peak_slot", "峰值时段", k["peak_slot"], "slot", "峰值负荷所在 slot", "cpw_app.ads_kpi",
                 f"slot {k['peak_slot']} = {_time_label(int(k['peak_slot']))}" if k["peak_slot"] else ""),
            item("peak_load_ratio", "峰值负载率", peak_ratio, "ratio", "峰值负荷 ÷ 全量额定容量", "cpw_app.ads_kpi"),
            item("outage_missing_rate_all", "故障窗口缺测率（任务书全量口径）",
                 _num(k["outage_missing_rate_all"]) if fault_day else None, "ratio",
                 "有桩缺测格数 ÷ (28,110 × 12)", "cpw_app.ads_kpi",
                 "故障窗口 2026-09-07 slot 69–80" if fault_day else "非故障日无定义"),
            item("outage_missing_rate_piled", "有桩网格故障窗口缺测率",
                 _num(k["outage_missing_rate_piled"]) if fault_day else None, "ratio",
                 "有桩缺测格数 ÷ (5,000 × 12)", "cpw_app.ads_kpi",
                 "故障窗口 2026-09-07 slot 69–80" if fault_day else "非故障日无定义"),
            item("outage_missing_rate_all_observed", "全网格实际缺测率",
                 _num(k["outage_missing_rate_all_observed"]) if fault_day else None, "ratio",
                 "全网格缺测格数 ÷ (28,110 × 12)", "cpw_app.ads_kpi",
                 "数据质量面板口径" if fault_day else "非故障日无定义"),
        ]
        data: dict[str, Any] = {
            "date": date,
            "slot": slot,
            "district": district,
            "kpis": kpis,
            "district_count": 16,
            "street_count": 226,
            "grids_with_pile": 5000,
        }
        if slot > 0:
            row = self.repo.fetch_one(
                "SELECT COUNT(*) AS n, COUNT(charge_load_kw) AS n_power, SUM(missing_power) AS miss_power,"
                " COUNT(veh_count) AS n_veh, SUM(missing_vehicle) AS miss_veh,"
                " COUNT(charging_veh_count) AS n_chg, SUM(missing_vehicle) AS miss_chg,"
                " SUM(charge_load_kw) AS charge_load_kw, SUM(veh_count) AS veh_count,"
                " SUM(charging_veh_count) AS charging_veh_count"
                " FROM dws_panel WHERE date=%s AND slot=%s",
                (date, slot),
            ) or {}
            n = int(row.get("n") or 0)

            def q_flag(valid: int, miss: int) -> str:
                if valid == 0:
                    return "missing"
                return "partial" if miss > 0 else "ok"

            data["slot_metrics"] = {
                "charge_load_kw": {
                    "value": _num(row.get("charge_load_kw")), "unit": "kW",
                    "quality": q_flag(int(row.get("n_power") or 0), int(row.get("miss_power") or 0)),
                },
                "veh_count": {
                    "value": _num(row.get("veh_count")), "unit": "辆",
                    "quality": q_flag(int(row.get("n_veh") or 0), int(row.get("miss_veh") or 0)),
                },
                "charging_veh_count": {
                    "value": _num(row.get("charging_veh_count")), "unit": "辆",
                    "quality": q_flag(int(row.get("n_chg") or 0), int(row.get("miss_chg") or 0)),
                },
            }
        return data

    # ------------------------------------------------------------------ heatmap
    def get_heatmap(
        self, date: str, metric: str, slot: int = 0, mode: str = "grid",
        zoom: float | None = None, bbox: str | None = None, limit: int = 28110,
        from_date: str | None = None, to_date: str | None = None,
    ) -> dict[str, Any]:
        if (from_date is None) != (to_date is None):
            raise HTTPException(status_code=422, detail="from_date 与 to_date 需同时提供")
        date_range: tuple[str, str] | None = None
        if from_date is not None and to_date is not None:
            if slot != 0:
                raise HTTPException(status_code=422, detail="日期区间热力图仅支持日度指标（slot=0）")
            _validate_date(from_date)
            _validate_date(to_date)
            if from_date > to_date:
                raise HTTPException(status_code=422, detail="from_date 不能晚于 to_date")
            date_range = (from_date, to_date)
        _validate_date(date)
        allowed = HISTORY_DAILY_METRICS if slot == 0 else HISTORY_SLOT_METRICS
        if metric not in allowed:
            raise HTTPException(
                status_code=422,
                detail=f"metric={metric!r} 不适用于 slot={slot}；允许：{', '.join(allowed)}",
            )
        unit = allowed[metric]["unit"]
        bbox_tuple: tuple[float, float, float, float] | None = None
        if bbox:
            try:
                parts = [float(x) for x in bbox.split(",")]
                if len(parts) != 4:
                    raise ValueError
                bbox_tuple = (parts[0], parts[1], parts[2], parts[3])
            except ValueError:
                raise HTTPException(status_code=422, detail="bbox 格式应为 min_lng,min_lat,max_lng,max_lat")

        if mode == "grid":
            points, aggregation, total_count = self._heatmap_grid(
                date, metric, slot, unit, date_range=date_range,
            )
        else:
            points, aggregation, total_count = self._heatmap_district(
                date, metric, slot, unit, date_range=date_range,
            )
        if bbox_tuple is not None:
            min_lng, min_lat, max_lng, max_lat = bbox_tuple
            points = [
                p for p in points
                if p.get("lng") is not None and p.get("lat") is not None
                and min_lng <= p["lng"] <= max_lng and min_lat <= p["lat"] <= max_lat
            ]
        if len(points) > limit:
            points = points[:limit]
        vals = [float(p["value"]) for p in points if p.get("value") is not None]
        if vals:
            p99 = float(np.percentile(np.asarray(vals, dtype=float), 99))
            vmax = p99 if p99 > 0 else 0.0
        else:
            vmax = 0.0
        return {
            "date": date_range[1] if date_range else date,
            "date_range": list(date_range) if date_range else None,
            "slot": slot,
            "metric": metric,
            "unit": unit,
            "mode": mode,
            "aggregation": aggregation,
            "color_domain": {"min": 0, "max": round(vmax, 4), "method": "p99_sqrt"},
            "points": points,
            "returned_count": len(points),
            "total_count": total_count,
        }

    def _heatmap_grid(
        self, date: str, metric: str, slot: int, unit: str,
        *, date_range: tuple[str, str] | None = None,
    ) -> tuple[list[dict], str, int]:
        if slot == 0:
            if date_range is not None:
                start, end = date_range
                if metric == "load_ratio":
                    val_expr = (
                        "SUM(CASE WHEN h.capacity_kw>0 AND h.valid_slots>0 THEN h.avg_charge_load_kw ELSE 0 END)"
                        " / NULLIF(SUM(CASE WHEN h.capacity_kw>0 AND h.valid_slots>0 THEN h.capacity_kw ELSE 0 END), 0)"
                    )
                elif metric == "pile_count":
                    val_expr = "MAX(h.pile_count)"
                elif metric in ("avg_charge_load_kw", "avg_veh_count", "avg_charging_veh_count"):
                    val_expr = f"AVG(h.{metric})"
                else:
                    val_expr = f"SUM(h.{metric})"
                rows = self.repo.fetch_all(
                    f"SELECT g.grid_id, g.lng, g.lat, g.district, g.street, {val_expr} AS value,"
                    " MAX(h.capacity_kw) AS capacity_kw, SUM(COALESCE(h.valid_slots, 0)) AS valid_slots"
                    " FROM dim_grid g LEFT JOIN ads_grid_heatmap h"
                    " ON h.grid_id = g.grid_id AND h.date BETWEEN %s AND %s"
                    " GROUP BY g.grid_id, g.lng, g.lat, g.district, g.street"
                    " ORDER BY g.grid_id",
                    (start, end),
                )
            else:
                rows = self.repo.fetch_all(
                    f"SELECT g.grid_id, g.lng, g.lat, g.district, g.street, h.{metric} AS value,"
                    " h.capacity_kw, h.valid_slots"
                    " FROM dim_grid g LEFT JOIN ads_grid_heatmap h"
                    " ON h.grid_id = g.grid_id AND h.date = %s"
                    " ORDER BY g.grid_id",
                    (date,),
                )
            points: list[dict] = []
            for r in rows:
                val = _num(r["value"])
                quality = "ok"
                if val is None:
                    if metric == "load_ratio" and not r.get("capacity_kw"):
                        quality = "undefined"
                    elif r.get("valid_slots") is None:
                        quality = "missing"
                    else:
                        quality = "missing"
                if metric == "load_ratio" and not r.get("capacity_kw"):
                    quality = "undefined"
                points.append({
                    "grid_id": r["grid_id"], "lng": _num(r["lng"]), "lat": _num(r["lat"]),
                    "district": r["district"], "street": r["street"], "value": val,
                    "unit": unit, "quality": quality,
                })
            return points, "grid_center", 28110
        # slot 1..96 (5,000 piled grids)
        if metric == "load_ratio":
            val_expr = (
                "CASE WHEN p.missing_power=1 THEN NULL"
                " WHEN p.capacity_kw IS NULL OR p.capacity_kw=0 THEN NULL"
                " ELSE p.charge_load_kw / p.capacity_kw END"
            )
        else:
            val_expr = f"p.{metric}"
        rows = self.repo.fetch_all(
            f"SELECT p.grid_id, g.lng, g.lat, g.district, g.street, {val_expr} AS value,"
            " p.capacity_kw, p.missing_power, p.missing_vehicle"
            " FROM dws_panel p JOIN dim_grid g ON g.grid_id = p.grid_id"
            " WHERE p.date=%s AND p.slot=%s ORDER BY p.grid_id",
            (date, slot),
        )
        points = []
        for r in rows:
            val = _num(r["value"])
            quality = "ok"
            if metric in ("veh_count", "charging_veh_count"):
                if r["missing_vehicle"] == 1 or val is None:
                    val, quality = None, "missing"
            elif metric == "load_ratio":
                if not r.get("capacity_kw"):
                    val, quality = None, "undefined"
                elif r["missing_power"] == 1 or val is None:
                    val, quality = None, "missing"
            elif r["missing_power"] == 1 or val is None:
                val, quality = None, "missing"
            points.append({
                "grid_id": r["grid_id"], "lng": _num(r["lng"]), "lat": _num(r["lat"]),
                "district": r["district"], "street": r["street"], "value": val,
                "unit": unit, "quality": quality,
            })
        return points, "grid_center", 5000

    def _heatmap_district(
        self, date: str, metric: str, slot: int, unit: str,
        *, date_range: tuple[str, str] | None = None,
    ) -> tuple[list[dict], str, int]:
        if slot == 0:
            if date_range is not None:
                start, end = date_range
                if metric == "pile_count":
                    # Static pile count per grid: deduplicate across dates first so N-day range does not multiply by N.
                    rows = self.repo.fetch_all(
                        "SELECT g.district, COUNT(*) AS count, SUM(COALESCE(gp.val, 0)) AS value"
                        " FROM dim_grid g LEFT JOIN ("
                        "  SELECT grid_id, MAX(pile_count) AS val FROM ads_grid_heatmap"
                        "  WHERE date BETWEEN %s AND %s GROUP BY grid_id"
                        ") gp ON gp.grid_id = g.grid_id"
                        " GROUP BY g.district ORDER BY g.district",
                        (start, end),
                    )
                else:
                    if metric == "load_ratio":
                        expr = (
                            "SUM(CASE WHEN h.capacity_kw>0 AND h.valid_slots>0 THEN h.avg_charge_load_kw ELSE 0 END)"
                            " / NULLIF(SUM(CASE WHEN h.capacity_kw>0 AND h.valid_slots>0 THEN h.capacity_kw ELSE 0 END), 0)"
                        )
                    elif metric in ("avg_charge_load_kw", "avg_veh_count", "avg_charging_veh_count"):
                        expr = f"SUM(h.{metric}) / NULLIF(COUNT(DISTINCT h.date), 0)"
                    else:
                        expr = f"SUM(COALESCE(h.{metric}, 0))"
                    rows = self.repo.fetch_all(
                        f"SELECT g.district, COUNT(DISTINCT g.grid_id) AS count, {expr} AS value"
                        " FROM dim_grid g LEFT JOIN ads_grid_heatmap h"
                        " ON h.grid_id=g.grid_id AND h.date BETWEEN %s AND %s"
                        " GROUP BY g.district ORDER BY g.district",
                        (start, end),
                    )
            else:
                if metric == "load_ratio":
                    expr = (
                        "SUM(CASE WHEN h.capacity_kw>0 AND h.valid_slots>0 THEN h.avg_charge_load_kw ELSE 0 END)"
                        " / NULLIF(SUM(CASE WHEN h.capacity_kw>0 AND h.valid_slots>0 THEN h.capacity_kw ELSE 0 END),0)"
                    )
                elif metric in ("avg_charge_load_kw", "avg_veh_count", "avg_charging_veh_count"):
                    expr = f"AVG(h.{metric})"
                else:
                    expr = f"SUM(COALESCE(h.{metric}, 0))"
                rows = self.repo.fetch_all(
                    f"SELECT g.district, COUNT(*) AS count, {expr} AS value"
                    " FROM dim_grid g LEFT JOIN ads_grid_heatmap h"
                    " ON h.grid_id=g.grid_id AND h.date=%s"
                    " GROUP BY g.district ORDER BY g.district",
                    (date,),
                )
        else:
            if metric == "load_ratio":
                expr = (
                    "SUM(p.charge_load_kw) / NULLIF(SUM(CASE WHEN p.charge_load_kw IS NOT NULL THEN p.capacity_kw ELSE 0 END),0)"
                )
            else:
                expr = f"SUM(p.{metric})"
            rows = self.repo.fetch_all(
                f"SELECT g.district, COUNT(*) AS count, {expr} AS value"
                " FROM dws_panel p JOIN dim_grid g ON g.grid_id=p.grid_id"
                " WHERE p.date=%s AND p.slot=%s GROUP BY g.district ORDER BY g.district",
                (date, slot),
            )
        points = [
            {
                "district": r["district"], "count": int(r["count"]),
                "value": _num(r["value"]), "unit": unit,
                "quality": "ok" if _num(r["value"]) is not None else "missing",
            }
            for r in rows
        ]
        return points, "district", 16

    # ------------------------------------------------------------------ rankings
    def get_rankings(
        self, date: str, kind: str, district: str | None = None,
        metric: str = "energy_kwh", limit: int | None = None,
    ) -> dict[str, Any]:
        _validate_date(date)
        if metric not in ("energy_kwh", "pile_count"):
            raise HTTPException(status_code=422, detail="metric 仅支持 energy_kwh 或 pile_count")
        effective_limit = limit if limit is not None else (16 if kind == "district" else 10)
        effective_limit = max(1, min(50, int(effective_limit)))
        if kind == "district":
            rows = self.repo.fetch_all(
                f"SELECT district, {metric} AS value FROM ads_district_supply"
                " WHERE date=%s ORDER BY value DESC, district ASC LIMIT %s",
                (date, effective_limit),
            )
            items = [
                {
                    "rank": i + 1, "id": r["district"], "name": r["district"],
                    "district": r["district"], "value": _num(r["value"]),
                    "unit": "kWh" if metric == "energy_kwh" else "根", "quality": "ok",
                }
                for i, r in enumerate(rows)
            ]
        else:
            if district:
                rows = self.repo.fetch_all(
                    f"SELECT district, street, {metric} AS value FROM ads_street_daily"
                    " WHERE date=%s AND district=%s ORDER BY value DESC, street ASC LIMIT %s",
                    (date, district, effective_limit),
                )
            else:
                rows = self.repo.fetch_all(
                    f"SELECT district, street, {metric} AS value FROM ads_street_daily"
                    " WHERE date=%s ORDER BY value DESC, district ASC, street ASC LIMIT %s",
                    (date, effective_limit),
                )
            items = [
                {
                    "rank": i + 1, "id": r["street"], "name": r["street"],
                    "district": r["district"], "value": _num(r["value"]),
                    "unit": "kWh" if metric == "energy_kwh" else "根", "quality": "ok",
                }
                for i, r in enumerate(rows)
            ]
        return {
            "date": date, "kind": kind, "metric": metric,
            "unit": "kWh" if metric == "energy_kwh" else "根",
            "items": items,
        }

    # ------------------------------------------------------------------ daily trend
    def get_daily_trend(self, from_date: str, to_date: str, scope: str = "city", id: str | None = None) -> dict[str, Any]:
        days = _day_list(from_date, to_date)
        if scope != "city" and not id:
            raise HTTPException(status_code=422, detail="scope 非 city 时必须提供 id")
        if scope == "city":
            rows = self.repo.fetch_all(
                "SELECT date, energy_kwh, peak_load_kw, load_ratio FROM ads_kpi WHERE date BETWEEN %s AND %s",
                (from_date, to_date),
            )
        elif scope == "district":
            rows = self.repo.fetch_all(
                "SELECT date, energy_kwh, NULL AS peak_load_kw, load_ratio FROM ads_district_supply"
                " WHERE date BETWEEN %s AND %s AND district=%s",
                (from_date, to_date, id),
            )
        elif scope == "street":
            rows = self.repo.fetch_all(
                "SELECT date, energy_kwh, NULL AS peak_load_kw, load_ratio FROM ads_street_daily"
                " WHERE date BETWEEN %s AND %s AND street=%s",
                (from_date, to_date, id),
            )
        elif scope == "grid":
            rows = self.repo.fetch_all(
                "SELECT date, energy_kwh, NULL AS peak_load_kw, load_ratio FROM ads_grid_heatmap"
                " WHERE date BETWEEN %s AND %s AND grid_id=%s",
                (from_date, to_date, id),
            )
        else:
            raise HTTPException(status_code=422, detail="scope 非法")
        by_day = {str(r["date"]): r for r in rows}
        points = []
        for d in days:
            r = by_day.get(d)
            if r is None:
                points.append({
                    "date": d, "energy_kwh": None, "peak_load_kw": None,
                    "load_ratio": None, "quality": "missing",
                })
            else:
                energy = _num(r["energy_kwh"])
                points.append({
                    "date": d,
                    "energy_kwh": energy,
                    "peak_load_kw": _num(r["peak_load_kw"]),
                    "load_ratio": _num(r["load_ratio"]),
                    "quality": "ok" if energy is not None else "missing",
                })
        return {"scope": scope, "scope_id": id, "points": points}

    # ------------------------------------------------------------------ pile structure
    def get_pile_structure(self, date: str) -> dict[str, Any]:
        _validate_date(date)
        rows = self.repo.fetch_all(
            "SELECT group_key, pile_count, capacity_kw, count_share, capacity_share"
            " FROM ads_pile_structure WHERE date=%s",
            (date,),
        )
        if not rows:
            raise HTTPException(status_code=404, detail=f"{date} 桩型结构数据不存在，请先执行 ETL")
        by_group = {r["group_key"]: r for r in rows}
        groups = []
        for gk in GROUP_ORDER:
            r = by_group.get(gk)
            if not r:
                continue
            groups.append({
                "group_key": gk,
                "pile_types": PILE_GROUPS[gk],
                "pile_count": int(r["pile_count"]),
                "count_share": _num(r["count_share"]),
                "capacity_kw": _num(r["capacity_kw"]),
                "capacity_share": _num(r["capacity_share"]),
            })
        return {"date": date, "groups": groups}

    # ------------------------------------------------------------------ supply
    def get_supply(self, date: str, kind: str, limit: int = 50) -> dict[str, Any]:
        _validate_date(date)
        if kind not in ("gap", "idle"):
            raise HTTPException(status_code=422, detail="kind 仅支持 gap 或 idle")
        limit = max(1, min(50, int(limit)))
        if kind == "gap":
            rows = self.repo.fetch_all(
                "SELECT p.grid_id, g.lng, g.lat, g.district, g.street, p.gap_score AS score,"
                " p.demand_score, p.supply_score, p.pressure_score, p.idle_score,"
                " h.pile_count, h.load_ratio, h.avg_veh_count, h.capacity_kw"
                " FROM ads_grid_gap p JOIN dim_grid g ON g.grid_id=p.grid_id"
                " LEFT JOIN ads_grid_heatmap h ON h.grid_id=p.grid_id AND h.date=p.date"
                " WHERE p.date=%s ORDER BY p.gap_score DESC, p.grid_id ASC LIMIT %s",
                (date, limit),
            )
        else:
            rows = self.repo.fetch_all(
                "SELECT p.grid_id, g.lng, g.lat, g.district, g.street, p.idle_score AS score,"
                " p.demand_score, p.supply_score, p.pressure_score, p.gap_score,"
                " h.pile_count, h.load_ratio, h.avg_veh_count, h.capacity_kw"
                " FROM ads_grid_gap p JOIN dim_grid g ON g.grid_id=p.grid_id"
                " LEFT JOIN ads_grid_heatmap h ON h.grid_id=p.grid_id AND h.date=p.date"
                " WHERE p.date=%s AND p.idle_score IS NOT NULL"
                " ORDER BY p.idle_score DESC, COALESCE(h.pile_count,0) DESC, p.grid_id ASC LIMIT %s",
                (date, limit),
            )
        items = []
        for r in rows:
            items.append({
                "grid_id": r["grid_id"], "lng": _num(r["lng"]), "lat": _num(r["lat"]),
                "district": r["district"], "street": r["street"],
                "score": _num(r["score"]), "unit": "score",
                "demand_score": _num(r["demand_score"]),
                "supply_score": _num(r["supply_score"]),
                "pressure_score": _num(r["pressure_score"]),
                "pile_count": int(r["pile_count"]) if r.get("pile_count") is not None else 0,
                "load_ratio": _num(r.get("load_ratio")),
                "avg_veh_count": _num(r.get("avg_veh_count")),
                "capacity_kw": _num(r.get("capacity_kw")),
                "quality": "ok" if _num(r["score"]) is not None else "missing",
            })
        formula = "0.45D + 0.25(100-S) + 0.30P"
        scope_note = (
            "D=日均车流÷全市车流p99，S=桩数÷有桩网格桩数中位数，P=日负载率÷有桩负载率p99，各乘100截入0–100；"
            "无桩网格 S、P 取 0 仅用于打分，原负载率仍无定义；旧公式用充电车数会导致无桩格恒为25分。"
            "闲置候选仅取有桩且日负载率有效网格，idle_score=100-P，同分桩多优先再按 grid_id。"
        )
        return {
            "date": date, "kind": kind, "formula": formula,
            "scope_note": scope_note, "items": items,
        }

    # ------------------------------------------------------------------ timeseries
    def get_timeseries(self, date: str, metric: str, scope: str = "city", id: str | None = None) -> dict[str, Any]:
        _validate_date(date)
        if metric not in HISTORY_SLOT_METRICS:
            raise HTTPException(
                status_code=422,
                detail=f"metric={metric!r} 不是分时枚举；允许：{', '.join(HISTORY_SLOT_METRICS)}",
            )
        if scope not in ("city", "district", "street", "grid"):
            raise HTTPException(status_code=422, detail="scope 仅支持 city/district/street/grid")
        if scope != "city" and not id:
            raise HTTPException(status_code=422, detail="scope 非 city 时必须提供 id")
        unit = HISTORY_SLOT_METRICS[metric]["unit"]

        where = ["p.date=%s"]
        params: list[Any] = [date]
        # City/grid scopes never filter on dim_grid attributes; skipping the join nearly
        # quarters the aggregation time on 480k-row dws_panel scans.
        join = (
            "FROM dws_panel p"
            if scope in ("city", "grid")
            else "FROM dws_panel p JOIN dim_grid g ON g.grid_id=p.grid_id"
        )
        if scope == "district":
            where.append("g.district=%s")
            params.append(id)
        elif scope == "street":
            where.append("g.street=%s")
            params.append(id)
        elif scope == "grid":
            where.append("p.grid_id=%s")
            params.append(id)

        is_vehicle = metric in ("veh_count", "charging_veh_count")
        missing_col = "missing_vehicle" if is_vehicle else "missing_power"

        if scope == "grid":
            if metric == "load_ratio":
                val_expr = (
                    "CASE WHEN p.missing_power=1 THEN NULL"
                    " WHEN p.capacity_kw IS NULL OR p.capacity_kw=0 THEN NULL"
                    " ELSE p.charge_load_kw / p.capacity_kw END"
                )
            else:
                val_expr = f"p.{metric}"
            sql = (
                f"SELECT p.slot, {val_expr} AS value, p.missing_power, p.missing_vehicle, p.capacity_kw"
                f" {join} WHERE {' AND '.join(where)} ORDER BY p.slot"
            )
            rows = self.repo.fetch_all(sql, tuple(params))
            by_slot = {int(r["slot"]): r for r in rows}
            if not by_slot:
                raise HTTPException(status_code=404, detail=f"未找到 {scope}={id} 在 {date} 的分时数据")
            points = []
            for slot in range(1, 97):
                r = by_slot.get(slot)
                val: Any = None
                quality = "missing"
                if r is not None:
                    val = _num(r["value"])
                    if metric == "load_ratio" and not r.get("capacity_kw"):
                        quality = "undefined"
                    elif r.get(missing_col) == 1 or val is None:
                        quality = "missing"
                    else:
                        quality = "ok"
                points.append({"slot": slot, "time_label": _time_label(slot), "value": val, "quality": quality})
        else:
            if metric == "load_ratio":
                val_expr = (
                    "SUM(p.charge_load_kw) / NULLIF(SUM(CASE WHEN p.missing_power=0 THEN p.capacity_kw ELSE 0 END),0)"
                )
            else:
                val_expr = f"SUM(p.{metric})"
            sql = (
                f"SELECT p.slot, {val_expr} AS value, COUNT(*) AS total_rows,"
                f" SUM(CASE WHEN p.{missing_col}=1 THEN 1 ELSE 0 END) AS missing_rows,"
                f" COUNT(p.{'charge_load_kw' if not is_vehicle else 'veh_count'}) AS valid_rows"
                f" {join} WHERE {' AND '.join(where)} GROUP BY p.slot ORDER BY p.slot"
            )
            rows = self.repo.fetch_all(sql, tuple(params))
            by_slot = {int(r["slot"]): r for r in rows}
            if not by_slot:
                raise HTTPException(status_code=404, detail=f"未找到 {scope}={id} 在 {date} 的分时数据")
            points = []
            for slot in range(1, 97):
                r = by_slot.get(slot)
                val = None
                quality = "missing"
                if r is not None:
                    val = _num(r["value"])
                    valid = int(r.get("valid_rows") or 0)
                    miss = int(r.get("missing_rows") or 0)
                    if valid == 0 or val is None:
                        quality = "missing"
                    elif miss > 0:
                        quality = "partial"
                    else:
                        quality = "ok"
                points.append({"slot": slot, "time_label": _time_label(slot), "value": val, "quality": quality})

        return {
            "date": date, "scope": scope, "scope_id": id, "metric": metric,
            "unit": unit, "points": points,
        }

    # ------------------------------------------------------------------ grid detail
    def get_grid_detail(self, grid_id: str, date: str, slot: int = 0) -> dict[str, Any]:
        _validate_date(date)
        grid = self.repo.fetch_one(
            "SELECT grid_id, district, street, lng, lat FROM dim_grid WHERE grid_id=%s", (grid_id,)
        )
        if not grid:
            raise HTTPException(status_code=404, detail=f"网格不存在：{grid_id}")
        h = self.repo.fetch_one(
            "SELECT * FROM ads_grid_heatmap WHERE date=%s AND grid_id=%s", (date, grid_id)
        )
        if h is None:
            h = {}

        def metric_item(key: str, label: str, value: Any, unit: str, quality: str = "ok") -> dict[str, Any]:
            return {
                "key": key, "label": label, "value": _num(value), "unit": unit,
                "quality": quality if _num(value) is not None else ("undefined" if quality == "undefined" else "missing"),
                "source_table": "cpw_app.ads_grid_heatmap",
            }

        pile_cnt = int(h.get("pile_count") or 0)
        cap = _num(h.get("capacity_kw"))
        avg_veh = _num(h.get("avg_veh_count"))
        load_ratio = _num(h.get("load_ratio"))
        load_quality = "ok" if load_ratio is not None else ("undefined" if not cap else "missing")
        ratio_val = (avg_veh / pile_cnt) if (pile_cnt > 0 and avg_veh is not None) else None
        ratio_quality = "ok" if ratio_val is not None else "undefined"
        metrics = [
            metric_item("energy_kwh", "日充电量", h.get("energy_kwh"), "kWh"),
            metric_item("avg_charge_load_kw", "日均功率", h.get("avg_charge_load_kw"), "kW"),
            metric_item("capacity_kw", "装机容量", h.get("capacity_kw"), "kW"),
            {
                "key": "load_ratio", "label": "平均负载率", "value": load_ratio, "unit": "ratio",
                "quality": load_quality, "source_table": "cpw_app.ads_grid_heatmap",
            },
            metric_item("pile_count", "充电桩", pile_cnt, "根"),
            metric_item("avg_veh_count", "日均车流", avg_veh, "辆"),
            metric_item("avg_charging_veh_count", "日均充电车", h.get("avg_charging_veh_count"), "辆"),
            {
                "key": "vehicle_pile_ratio", "label": "车桩比", "value": _num(ratio_val),
                "unit": "辆/根", "quality": ratio_quality, "source_table": "cpw_app.ads_grid_heatmap",
            },
        ]
        data: dict[str, Any] = {
            "date": date,
            "grid": {
                "grid_id": grid["grid_id"], "lng": _num(grid["lng"]), "lat": _num(grid["lat"]),
                "district": grid["district"], "street": grid["street"], "slot": slot,
            },
            "metrics": metrics,
        }
        if slot > 0:
            row = self.repo.fetch_one(
                "SELECT charge_load_kw, veh_count, charging_veh_count, capacity_kw,"
                " missing_power, missing_vehicle"
                " FROM dws_panel WHERE date=%s AND slot=%s AND grid_id=%s",
                (date, slot, grid_id),
            )
            if row is None:
                data["slot_metrics"] = {
                    "charge_load_kw": {"value": None, "unit": "kW", "quality": "missing"},
                    "veh_count": {"value": None, "unit": "辆", "quality": "missing"},
                    "charging_veh_count": {"value": None, "unit": "辆", "quality": "missing"},
                }
            else:
                def sm(key: str, miss: int, unit_: str) -> dict[str, Any]:
                    val = None if miss == 1 else _num(row.get(key))
                    return {"value": val, "unit": unit_, "quality": "ok" if val is not None else "missing"}

                data["slot_metrics"] = {
                    "charge_load_kw": sm("charge_load_kw", int(row["missing_power"] or 0), "kW"),
                    "veh_count": sm("veh_count", int(row["missing_vehicle"] or 0), "辆"),
                    "charging_veh_count": sm("charging_veh_count", int(row["missing_vehicle"] or 0), "辆"),
                }
        return data

    # ------------------------------------------------------------------ quality
    def get_quality(self, date: str = "2026-09-07") -> dict[str, Any]:
        _validate_date(date)
        rows = self.repo.fetch_all("SELECT * FROM ads_quality WHERE date=%s", (date,))
        by_key = {r["metric_key"]: r for r in rows}
        items = []
        pending = []
        # stable order as defined by QUALITY_KEYS + any extra keys
        ordered_keys = list(QUALITY_KEYS) + [k for k in by_key if k not in QUALITY_KEYS]
        for key in ordered_keys:
            r = by_key.get(key)
            if r is None:
                pending.append(key)
                continue
            val = _num(r["metric_value"])
            items.append({
                "key": key,
                "label": QUALITY_LABELS.get(key, key),
                "value": val,
                "unit": r["unit"],
                "numerator": _num(r["numerator"]),
                "denominator": _num(r["denominator"]),
                "quality": "ok" if val is not None else "undefined",
                "source_table": r["source_table"],
                "note": r["note"],
            })
        return {
            "date": date,
            "items": items,
            "pending_verification": pending,
            "definitions": {"missing": "缺测", "zero": "有效零值"},
        }
