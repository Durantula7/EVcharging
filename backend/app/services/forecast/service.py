"""Read published forecasts for the HTTP API and the read-only agent."""
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from functools import cached_property, lru_cache
import json

import numpy as np
from fastapi import HTTPException

from app.data_sources.mysql_repo import MySQLRepository
from app.schemas.common import SHANGHAI_TZ, shanghai_now_iso
from . import WarningThreshold, evaluate_grid_warning
from .evaluation import BAND, point
from .model import BLIND, ROLLING
from .panel import DAYS, profiles

DATE = DAYS[-1]
RULES = {
    "F-OVERLOAD": ("p0", "预测功率与额定容量之比"),
    "F-QUEUE": ("p1", "预测充电车数与桩数之比"),
}
COLUMNS = {0: "blind_kw,blind_cars", 1: "charge_load,predicted_charging_veh_count",
           2: "kw2,cars2", 3: "kw3,cars3", 4: "kw4,cars4"}
SCOPES = {"grid": "grid_id", "district": "district", "street": "street"}


def instant(date, slot):
    return datetime.fromisoformat(date).replace(tzinfo=SHANGHAI_TZ) + timedelta(minutes=(slot - 1) * 15)


def target(date, slot):
    stamp = instant(date, slot)
    return stamp.date().isoformat(), (slot - 1) % 96 + 1


def check_scope(scope, key):
    if scope != "city" and (scope not in SCOPES or not key):
        raise HTTPException(422, "查询区域或网格时须指定 id")


@lru_cache(maxsize=2)
def _grids(batch):
    db = MySQLRepository(readonly=True)
    try:
        rows = db.fetch_all("SELECT * FROM forecast_grid") if db.fetch_one(
            "SHOW TABLES LIKE %s", ("forecast_grid",)) else []
        return {r["grid_id"]: r for r in (rows or profiles(db))}
    finally:
        db.close()


@lru_cache(maxsize=48)
def _values(batch, slot, step):
    # Cache immutable predictions by publication ID only. Thresholds are read on every request.
    db = MySQLRepository(readonly=True)
    try:
        power, vehicles = COLUMNS[step].split(",")
        rows = db.fetch_all(f"SELECT grid_id,{power},{vehicles},actual_kw,model_name,placeholder "
                            "FROM ads_forecast WHERE data_date=%s AND slot=%s",
                            (DATE, slot))
        # Both experiments share one grid row. Its model tag describes the rolling columns.
        if not rows or any(r.get("placeholder") or r.get("model_name") != ROLLING for r in rows):
            raise HTTPException(503, "预测网格缺失或混入占位数据、其他模型")
        return {r["grid_id"]: (r[power], r[vehicles], r["actual_kw"]) for r in rows}
    finally:
        db.close()


class ForecastQuery:
    def __init__(self, experiment="rolling", write=False):
        self.db = MySQLRepository(readonly=not write)
        self.model = BLIND if experiment == "blind" else ROLLING
        self.blind = experiment == "blind"

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.db.close()

    @cached_property
    def metrics(self):
        row = self.db.fetch_one("""SELECT m.*, e.details FROM ads_forecast_metrics m
                                JOIN forecast_evaluation e USING(date,model_name)
                                WHERE m.date=%s AND m.model_name=%s""",
                                (DATE, self.model))
        # The repository may supply a historical baseline on MySQL 1146.
        # It is not a published forecast and has no evaluation document.
        if not row or row.get("placeholder") or not row.get("batch_id") or not row.get("details"):
            raise HTTPException(503, "预测批次尚未生成，请执行 scripts/forecast/train.py")
        try:
            details = json.loads(row.pop("details"))
            if not isinstance(details, dict):
                raise ValueError
        except (ValueError, TypeError) as exc:
            raise HTTPException(503, "预测评估数据不可用") from exc
        row = {**details, **row}
        return row

    def verify_batch(self):
        current = self.db.fetch_one(
            "SELECT batch_id FROM ads_forecast_metrics WHERE date=%s AND model_name=%s AND placeholder=0",
            (DATE, self.model))
        if not current or current.get("batch_id") != self.metrics["batch_id"]:
            raise HTTPException(503, "预测批次发生变化，请重新查询")

    @cached_property
    def grids(self):
        return _grids(self.metrics["batch_id"])

    @cached_property
    def rules(self):
        rows = self.db.fetch_all("SELECT rule_id,threshold,enabled FROM forecast_rules ORDER BY rule_id")
        return {r["rule_id"]: dict(r, enabled=bool(r["enabled"]), level=RULES[r["rule_id"]][0],
                description=RULES[r["rule_id"]][1], comparison=">", unit="ratio", adjustable=True)
                for r in rows if r["rule_id"] in RULES}

    @cached_property
    def thresholds(self):
        load, cars = self.rules["F-OVERLOAD"], self.rules["F-QUEUE"]
        return WarningThreshold(load["threshold"], cars["threshold"], load["enabled"], cars["enabled"])

    def update_rule(self, rule, threshold, enabled):
        if rule not in RULES:
            raise HTTPException(404, "未知预测规则")
        if not 0 < threshold <= 1:
            raise HTTPException(422, "预警阈值应大于 0 且不超过 1")
        self.db.execute("UPDATE forecast_rules SET threshold=%s,enabled=COALESCE(%s,enabled) WHERE rule_id=%s",
                        (threshold, enabled, rule))
        self.__dict__.pop("rules", None)
        self.__dict__.pop("thresholds", None)
        return self.rules[rule]

    def series(self, date, scope="city", key=None, start=1, end=96):
        check_scope(scope, key)
        if start > end:
            raise HTTPException(422, "开始时段不能晚于结束时段")
        if date != DATE:
            raise HTTPException(404, "仅 2026-09-07 有实验集预测")
        band = self.db.fetch_one(
            "SELECT lo,hi,samples FROM forecast_calibration WHERE date=%s AND model_name=%s AND scope=%s AND scope_id=%s",
            (date, self.model, scope, key if scope != "city" else ""))
        if not band:
            raise HTTPException(404, "该范围暂无有桩网格的预测")
        if scope == "city":
            records = self.db.fetch_all(
                """SELECT slot,actual_kw,predicted_kw,baseline_kw,forecast_total_kw,valid_count,expected_count,placeholder
                   FROM ads_forecast_series WHERE date=%s AND model_name=%s AND slot BETWEEN %s AND %s ORDER BY slot""",
                (date, self.model, start, end))
        else:
            column = "blind_kw" if self.blind else "charge_load"
            dimension = "forecast_grid" if self.db.fetch_one(
                "SELECT 1 FROM information_schema.tables WHERE table_schema=DATABASE() AND table_name='forecast_grid'"
            ) else "dim_grid"
            records = self.db.fetch_all(
                f"""SELECT slot,SUM(IF(valid,actual_kw,NULL)) actual_kw,SUM(IF(valid,pred,NULL)) predicted_kw,
                    IF(COUNT(IF(valid,baseline_kw,NULL))=SUM(valid),SUM(IF(valid,baseline_kw,NULL)),NULL)
                    baseline_kw,SUM(pred) forecast_total_kw,
                    CAST(SUM(valid) AS UNSIGNED) valid_count,COUNT(*) expected_count,MAX(invalid) placeholder FROM
                    (SELECT f.slot,f.actual_kw,f.{column} pred,f.baseline_kw,
                      (f.placeholder OR f.model_name<>%s) invalid,
                      (f.actual_kw IS NOT NULL AND f.{column} IS NOT NULL) valid
                     FROM ads_forecast f JOIN {dimension} d ON d.grid_id=f.grid_id
                     WHERE f.data_date=%s AND d.{SCOPES[scope]}=%s AND f.slot BETWEEN %s AND %s) paired
                    GROUP BY slot ORDER BY slot""", (ROLLING, date, key, start, end))
        if any(row.pop("placeholder", False) for row in records):
            raise HTTPException(503, "预测曲线混入占位数据或其他模型")
        points = [point(**row, lo=band["lo"], hi=band["hi"]) for row in records]
        return dict(date=date, scope=scope, scope_id=key, model_name=self.model, placeholder=False,
                    band_method=BAND, calibration_samples=band["samples"], points=points)

    def cells(self, date, slot, horizon=1, scope="city", key=None, thresholds=None):
        check_scope(scope, key)
        if date != DATE:
            return
        values = _values(self.metrics["batch_id"], slot, 0 if self.blind else horizon)
        t = thresholds or self.thresholds
        stamp = instant(date, 1 if self.blind else slot - horizon).isoformat()
        for gid, info in self.grids.items():
            if scope != "city" and info[SCOPES[scope]] != key:
                continue
            load, cars, actual = values.get(gid, (None, None, None))
            capacity = info["capacity_kw"]
            risk = evaluate_grid_warning(load, capacity, cars, info["pile_count"], t)
            yield dict(info, date=date, slot=slot, target_slot=slot, target_date=date, issued_at=stamp,
                       horizon=horizon, model_name=self.model, placeholder=False, actual_kw=actual,
                       error_kw=load - actual if load is not None and actual is not None else None,
                       predicted_charge_load_kw=load, predicted_charging_veh_count=cars,
                       predicted_load_ratio=load / capacity if capacity and load is not None else None,
                       risk=risk, quality="missing" if risk == "missing" else "ok",
                       overload_enabled=t.overload_enabled, queue_enabled=t.queue_enabled,
                       overload_threshold=t.overload_ratio if t.overload_enabled else None,
                       queue_threshold=t.queue_ratio if t.queue_enabled else None)

    def overview(self, date, slot, scope="city", key=None, thresholds=None):
        warnings = []
        for h in range(1, 5):
            day, s = target(date, slot + h)
            counts = Counter(r["risk"] for r in self.cells(day, s, h, scope, key, thresholds))
            risk = next((k for k in ("overload", "queue", "missing", "normal") if counts[k]), "missing")
            warnings.append(dict(target_date=day, target_slot=s, horizon=h, risk=risk,
                                 model_name=self.model, placeholder=False, quality=(
                                     "missing" if risk == "missing" else "partial" if counts["missing"] else "ok"),
                                 overload_count=counts["overload"], queue_count=counts["queue"],
                                 missing_count=counts["missing"]))
        available = date == DATE or any(w["target_date"] == DATE for w in warnings)
        metrics = {k: v for k, v in self.metrics.items()
                   if k not in ("date", "model_name", "evaluation_scope", "batch_id", "placeholder")}
        if not available:
            metrics = {k: 0 if k.endswith("count") else None for k in metrics}
        return dict(date=date, slot=slot, model_name=self.model, placeholder=False,
                    horizon_slots=None if self.blind else 1, lookahead_slots=4,
                    evaluation_scope=self.metrics["evaluation_scope"], metrics=metrics, warnings=warnings)

    def heatmap(self, date, slot, horizon, metric, mode, bbox, limit):
        units = {"predicted_charge_load_kw": "kW", "predicted_load_ratio": "ratio",
                 "predicted_charging_veh_count": "辆"}
        if metric not in units:
            raise HTTPException(422, "不支持该预测指标")
        unit = units[metric]
        cells = list(self.cells(date, slot, horizon))
        if not cells:
            raise HTTPException(404, "目标日期无预测")
        if mode == "district":
            districts = defaultdict(list)
            for cell in cells:
                districts[cell["district"]].append(cell)
            cells = [aggregate(d, group) for d, group in districts.items()]
        total = len(cells)
        if bbox:
            try:
                x1, y1, x2, y2 = map(float, bbox.split(","))
                if not (x1 < x2 and y1 < y2):
                    raise ValueError
            except ValueError:
                raise HTTPException(422, "bbox 应为西经度,南纬度,东经度,北纬度")
            cells = [c for c in cells if x1 <= c["lng"] <= x2 and y1 <= c["lat"] <= y2]
        points = [dict(grid_id=c["grid_id"], lng=c["lng"], lat=c["lat"], district=c["district"],
                       street=c["street"], value=c[metric], unit=unit, risk=c["risk"],
                       actual_kw=c.get("actual_kw") if metric == "predicted_charge_load_kw" else None,
                       prediction_only=mode == "grid" and c["actual_kw"] is None,
                       quality="ok" if c[metric] is not None else "missing") for c in cells[:limit]]
        values = [p["value"] for p in points if p["value"] is not None]
        domain = dict(min=0, max=float(np.percentile(values, 99)) if values else 0, method="p99_sqrt")
        return dict(date=date, slot=slot, target_slot=slot, horizon=horizon, metric=metric, unit=unit,
                    mode=mode, aggregation="grid_center" if mode == "grid" else "district_sum",
                    color_domain=domain, points=points, returned_count=len(points), total_count=total,
                    model_name=self.model, placeholder=False)

    def alert(self, cell):
        overload = cell["risk"] == "overload"
        rule = "F-OVERLOAD" if overload else "F-QUEUE"
        ratio = self.rules[rule]["threshold"]
        base = cell["capacity_kw"] if overload else cell["pile_count"]
        value = cell["predicted_charge_load_kw"] if overload else cell["predicted_charging_veh_count"]
        # A frozen prediction for a slot is identical in every moving risk window.
        step = 1 if self.blind else cell["horizon"]
        aid = f'{self.metrics["batch_id"]}.{int(self.blind)}.{cell["slot"]}.{step}.{cell["grid_id"]}.{rule}'
        label = "预测负荷高于额定容量" if overload else "预测充电车数高于桩数"
        return dict(cell, alert_id=aid, rule_id=rule, level=RULES[rule][0], predicted_value=value,
                    threshold=ratio * base, unit="kW" if overload else "辆", message=f"{label}的 {ratio:.4g} 倍",
                    state="open")

    def alerts(self, date, first, horizon, scope, key, state, limit, selected=None):
        acked = {r["alert_id"]: r for r in self.db.fetch_all(
            "SELECT * FROM forecast_ack WHERE alert_id LIKE %s", (self.metrics["batch_id"] + ".%",))}
        items = []
        for h in range(1, horizon + 1):
            day, slot = target(date, first + h - 1)
            if selected is not None and slot != selected:
                continue
            for cell in self.cells(day, slot, h, scope, key):
                if cell["risk"] not in ("overload", "queue"):
                    continue
                item = self.alert(cell)
                if item["alert_id"] in acked:
                    item.update(acked[item["alert_id"]], state="acknowledged")
                    item["acknowledged_at"] = item["acknowledged_at"].replace(tzinfo=SHANGHAI_TZ).isoformat()
                if state in ("all", item["state"]):
                    items.append(item)
        items.sort(key=lambda r: (r["level"], r["target_slot"], r["threshold"] - r["predicted_value"]))
        return dict(items=items[:limit], total=len(items))

    def acknowledge(self, aid, user):
        prior = self.db.fetch_one("SELECT * FROM forecast_ack WHERE alert_id=%s", (aid,))
        try:
            batch, blind, slot, step, grid, rule = aid.split(".")
            if batch != self.metrics["batch_id"] or int(step) not in range(1, 5) or int(slot) not in range(1, 97):
                raise ValueError
            cell = next(self.cells(DATE, int(slot), int(step), "grid", grid))
            item = self.alert(cell)
            if cell["risk"] not in ("overload", "queue") or item["alert_id"] != aid:
                raise ValueError
        except (ValueError, StopIteration):
            raise HTTPException(404, "告警不存在或规则已变化")
        if not prior:
            self.db.execute("INSERT IGNORE INTO forecast_ack VALUES (%s,%s,%s)",
                            (aid, user, shanghai_now_iso()[:19].replace("T", " ")))
            prior = self.db.fetch_one("SELECT * FROM forecast_ack WHERE alert_id=%s", (aid,))
        item.update(prior, state="acknowledged")
        item["acknowledged_at"] = item["acknowledged_at"].replace(tzinfo=SHANGHAI_TZ).isoformat()
        return item


def aggregate(district, cells):
    capacity = sum(c["capacity_kw"] for c in cells)
    load = sum(c["predicted_charge_load_kw"] or 0 for c in cells)
    risks = {c["risk"] for c in cells}
    return dict(grid_id=district, district=district, street="",
                lng=sum(c["lng"] for c in cells) / len(cells), lat=sum(c["lat"] for c in cells) / len(cells),
                predicted_charge_load_kw=load, predicted_load_ratio=load / capacity if capacity else None,
                predicted_charging_veh_count=sum(c["predicted_charging_veh_count"] or 0 for c in cells),
                risk=next(r for r in ("overload", "queue", "missing", "normal") if r in risks))


def agent_rows(kind, filters):
    date = filters.get("date") or DATE
    experiment = "blind" if filters.get("experiment") == "blind" else "rolling"
    with ForecastQuery(experiment=experiment) as query:
        if kind == "rules":
            return list(query.rules.values())
        if date != DATE:
            return []
        scope, key = filters.get("scope") or "city", filters.get("id")
        for name in ("grid", "street", "district"):
            column = SCOPES[name]
            if filters.get(column):
                scope, key = name, filters[column]
                break
        if kind == "overview":
            return [{k: v for k, v in dict(query.metrics, date=date, experiment=experiment).items()
                     if k not in ("periods", "benchmarks")}]
        if kind == "series":
            batch = query.metrics.get("batch_id")
            if query.metrics.get("placeholder") or not batch:
                raise ValueError("缺少已发布预测批次。")
            slot = filters.get("slot")
            start = end = int(slot) if slot is not None else None
            data = query.series(date, scope, key, start or 1, end or 96)
            after = query.db.fetch_one(
                "SELECT batch_id FROM ads_forecast_metrics WHERE date=%s AND model_name=%s AND placeholder=0",
                (date, query.model))
            if not after or after["batch_id"] != batch:
                raise ValueError("预测批次发生变化，请重新查询。")
            return [dict(p, date=date, model_name=query.model, experiment=experiment,
                         batch_id=batch, placeholder=False) for p in data["points"]]
        start = int(filters.get("from_slot") or filters.get("slot") or 73)
        return [cell for h in range(1, int(filters.get("horizon") or 1) + 1)
                for cell in query.cells(*target(date, start + h - 1), h, scope, key)]
