"""Explicitly enabled development ports. Real tools query a small, read-only SQLite dataset.

The 79th slot uses synthetic grid observations with the coverage pattern in the
course example. No answers, rankings, percentage changes or forecast risks are stored.
"""
from __future__ import annotations

import asyncio
import sqlite3
import statistics
import time
from collections import deque
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Any

from app.agents.hive.mysql_ro import DataSourceTimeoutError, SqlExecutionError
from app.agents.semantic.dimensions import STATIC_STREET_TO_DISTRICT
from app.data_sources.ports import SOURCE_SEMANTICS_VERSION

STREETS = ("长海路街道", "张江镇", "桃浦镇", "新泾镇", "天平路街道", "五角场街道",
           "静安寺街道", "七宝镇", "大场镇", "南翔镇", "南京东路街道", "外滩街道")
DAY = "2026-09-07"


def _grid_id(i: int) -> str:
    # Include the grid linked by the existing workbench shortcut.
    return "125_120" if i == 25 else f"{100 + i}_122"


def _observations():
    # 34 common grids (one measured zero) plus six with intermittent coverage.
    missing = {2: {34}, 3: {35}, 4: {36}, 7: {37, 38, 39}}
    for day in range(1, 8):
        for i in range(40 + len(STREETS) - 1):
            for slot in range(1, 97):
                power = (16 + (i * 7 + day * 5) % 23 + max(0, 30 - abs(slot - 72))
                         + max(0, 18 - abs(slot - 35)))
                if i >= 40:
                    power *= 1 + (i + day) % 5
                if i == 46:
                    power = 5
                if slot == 79 and i < 40 and day >= 2:
                    if i in missing.get(day, ()):
                        power = None
                    elif i == 0:
                        power = 0
                    elif i < 33:
                        power = (133 if day == 7 else 131) + (i % 8 - 3.5) * 2
                    elif i == 33:
                        power = 132.4 if day == 7 else 129.02
                    elif day == 7:
                        power = 113.7 if i == 34 else 113
                    else:
                        power = 112.6 if i == 39 and day < 7 else 112
                        if day == 6 and i == 38:
                            power += 2.8
                yield (f"2026-09-{day:02}", slot, _grid_id(i), power, int(power is None),
                       600.0 if i < 40 else 1200.0, 10 + i, i % 5)


@lru_cache(maxsize=1)
def _dataset() -> bytes:
    db = sqlite3.connect(":memory:")
    db.executescript("""
        CREATE TABLE dim_grid(grid_id TEXT PRIMARY KEY, district TEXT, street TEXT, lng REAL, lat REAL);
        CREATE TABLE dim_pile_info(pile_id TEXT, grid_id TEXT, rated_power_kw REAL, build_year INT,
            station_id TEXT, operator TEXT, pile_type TEXT, status TEXT);
        CREATE TABLE dim_station_info(station_id TEXT, grid_id TEXT, operator TEXT, v2g_capable INT,
            pile_count INT, total_power_kw REAL);
        CREATE TABLE dws_panel(date TEXT, slot INT, grid_id TEXT, charge_load_kw REAL,
            missing_power REAL, capacity_kw REAL, veh_count INT, charging_veh_count INT,
            missing_vehicle INT DEFAULT 0, missing_pile INT DEFAULT 0);
        CREATE INDEX panel_scope ON dws_panel(date,slot,grid_id);
    """)
    for i, street in enumerate([STREETS[0]] * 39 + list(STREETS)):
        grid = _grid_id(i)
        db.execute("INSERT INTO dim_grid VALUES(?,?,?,?,?)",
                   (grid, STATIC_STREET_TO_DISTRICT[street], street, None, None))
        count = 2 + i % 7
        station, operator, capacity = f"S{i}", f"运营方{i % 3 + 1}", 600 if i < 40 else 1200
        db.execute("INSERT INTO dim_station_info VALUES(?,?,?,?,?,?)",
                   (station, grid, operator, int(i % 4 == 0), count, capacity))
        db.executemany("INSERT INTO dim_pile_info VALUES(?,?,?,?,?,?,?,?)",
                       [(f"{i}-{j}", grid, capacity / count, 2016 + j, station, operator,
                         "直流" if j % 2 else "交流", "正常") for j in range(count)])
    db.executemany("""INSERT INTO dws_panel(date,slot,grid_id,charge_load_kw,missing_power,
                       capacity_kw,veh_count,charging_veh_count) VALUES(?,?,?,?,?,?,?,?)""", _observations())
    db.executescript("""
        INSERT INTO dim_grid VALUES ('151_122', '黄浦区', '外滩街道', NULL, NULL);
        CREATE TABLE dim_grid_pile_profile AS SELECT grid_id, count(pile_id) pile_count
          FROM dim_grid LEFT JOIN dim_pile_info USING(grid_id) GROUP BY grid_id;
        CREATE TABLE ads_grid_heatmap AS SELECT date, grid_id, sum(charge_load_kw)*.25 energy_kwh,
          sum(charge_load_kw)/96 avg_charge_load_kw, sum(charge_load_kw)/96/capacity_kw load_ratio,
          capacity_kw, pile_count, count(charge_load_kw) valid_slots,
          avg(veh_count) avg_veh_count, avg(charging_veh_count) avg_charging_veh_count
          FROM dws_panel JOIN dim_grid_pile_profile USING(grid_id) GROUP BY date, grid_id;
        CREATE TABLE ads_quality AS SELECT date, 'outage_missing_rate_all_observed' metric_key,
          sum(missing_power) numerator, count(*) denominator, sum(missing_power)/count(*) metric_value,
          'ratio' unit, 'dws_panel' source_table, '样例全部网格与时段' note FROM dws_panel GROUP BY date;
        CREATE TABLE ads_grid_gap(date TEXT, grid_id TEXT, gap_score REAL, idle_score REAL,
          demand_score REAL, supply_score REAL, pressure_score REAL);
    """)
    # Same quantiles and weights as infra/etl/build_all_tables.py, computed from synthetic grids.
    for (day,) in db.execute("SELECT DISTINCT date FROM ads_grid_heatmap"):
        grids = db.execute("SELECT grid_id,avg_veh_count,pile_count,load_ratio FROM ads_grid_heatmap WHERE date=?",
                           (day,)).fetchall()
        p99_veh, p99_load = (statistics.quantiles([r[i] for r in grids], n=100, method="inclusive")[-1]
                             for i in (1, 3))
        median = statistics.median(r[2] for r in grids)
        for grid, vehicles, count, load in grids:
            demand, supply, pressure = [min(100, value * 100) for value in
                                        (vehicles / p99_veh, count / median, load / p99_load)]
            gap = .45 * demand + .25 * (100 - supply) + .30 * pressure
            db.execute("INSERT INTO ads_grid_gap VALUES(?,?,?,?,?,?,?)",
                       (day, grid, gap, 100 - pressure, demand, supply, pressure))
    for table, keys in (("ads_street_daily", ",district,street"), ("ads_district_supply", ",district"),
                        ("ads_kpi", "")):
        db.execute(f"""CREATE TABLE {table} AS WITH peaks AS (
          SELECT date{keys},max(power) peak_load_kw,slot peak_slot FROM (
            SELECT date{keys},slot,sum(charge_load_kw) power FROM dws_panel JOIN dim_grid USING(grid_id)
            GROUP BY date{keys},slot) GROUP BY date{keys})
          SELECT date{keys},
          sum(energy_kwh) energy_kwh, sum(capacity_kw) capacity_kw, sum(pile_count) pile_count,
          sum(energy_kwh)/24/sum(capacity_kw) load_ratio, peak_load_kw, peak_slot
          FROM ads_grid_heatmap JOIN dim_grid USING(grid_id) JOIN peaks USING(date{keys}) GROUP BY date{keys}""")
    result = db.serialize()
    db.close()
    return result


class SamplePorts:
    mode = "mock"
    version = SOURCE_SEMANTICS_VERSION

    def __init__(self, scenario: str = "normal", delays: dict[str, float] | None = None):
        self.scenario = scenario
        self.delays = delays or {}
        self.calls: deque[dict[str, Any]] = deque(maxlen=500)
        self.db = sqlite3.connect(":memory:", check_same_thread=False)
        self.db.deserialize(_dataset())
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA query_only=ON")

    async def _record(self, port, **kwargs):
        self.calls.append({"port": port, "at": time.perf_counter(), **kwargs})
        await asyncio.sleep(self.delays.get(port, 0))
        if self.scenario == f"{port}_timeout":
            raise DataSourceTimeoutError("样例查询超时，请缩小范围")

    def _rows(self, sql, params=(), limit=500):
        return [dict(r) for r in self.db.execute(sql, params).fetchmany(limit + 1)]

    def _result(self, port, rows, date=DAY, limit=500):
        if self.scenario == "empty":
            rows = []
        return dict(rows=rows[:limit], source=f"mock.{port}", mode="mock", data_time=date,
                    elapsed_ms=0.0, truncated=len(rows) > limit or self.scenario == "truncated")

    async def select(self, engine, sql, params=(), *, timeout_s=10, limit=500):
        await self._record(engine, sql=sql, params=params, limit=limit, timeout_s=timeout_s)
        if engine not in ("mysql", "hive") or not 1 <= limit <= 500 or not 0 < timeout_s <= 60:
            raise ValueError("无效的引擎或查询预算")
        try:
            rows = self._rows(sql.replace("cpw_app.", ""), params, limit)
        except sqlite3.Error as exc:
            raise SqlExecutionError(f"本地样例无法执行此查询：{exc}") from exc
        if self.scenario == "duplicate" and rows:
            rows.append(rows[0])
        return self._result(engine, rows, limit=limit)

    async def grid_get(self, grid_id):
        await self._record("hbase", grid_id=grid_id)
        rows = self._rows("SELECT * FROM ads_grid_heatmap JOIN dim_grid USING(grid_id) WHERE grid_id=? AND date=?",
                          (grid_id, DAY))
        return self._result("hbase.grid_latest", rows)

    async def street_scan(self, district, street, date, *, daily=False, slot=None):
        record = {"district": district, "street": street, "date": date, "daily": daily}
        if slot is not None:
            record["slot"] = slot
        await self._record("hbase", **record)
        sql = ("SELECT * FROM ads_street_daily WHERE district=? AND street=? AND date=?" if daily else
               """SELECT date, district, street, slot, sum(charge_load_kw) charge_load_kw,
                  count(*) grid_count, sum(missing_power) missing_count
                  FROM dws_panel JOIN dim_grid USING(grid_id) WHERE district=? AND street=? AND date=?
                  GROUP BY slot ORDER BY slot""")
        rows = self._rows(sql, (district, street, date))
        if slot is not None:
            try:
                rows = [row for row in rows if int(row.get("slot") or 0) == int(slot)]
            except (TypeError, ValueError):
                rows = []
        if rows and self.scenario == "duplicate":
            rows[-1] = rows[0]
        if rows and self.scenario == "missing_slot" and slot is None:
            rows.pop(70)
        return self._result("hbase.street_daily" if daily else "hbase.street_15min", rows, date)

    async def district_scan(self, district, date, *, daily=False, slot=None):
        record = {"district": district, "date": date, "daily": daily}
        if slot is not None:
            record["slot"] = slot
        await self._record("hbase", **record)
        sql = ("SELECT * FROM ads_district_supply WHERE district=? AND date=?" if daily else
               """SELECT date, district, slot, sum(charge_load_kw) charge_load_kw,
                  count(*) grid_count, sum(missing_power) missing_count
                  FROM dws_panel JOIN dim_grid USING(grid_id) WHERE district=? AND date=?
                  GROUP BY slot ORDER BY slot""")
        rows = self._rows(sql, (district, date))
        if slot is not None:
            try:
                rows = [row for row in rows if int(row.get("slot") or 0) == int(slot)]
            except (TypeError, ValueError):
                rows = []
        if rows and self.scenario == "duplicate":
            rows[-1] = rows[0]
        if rows and self.scenario == "missing_slot" and slot is None:
            rows.pop(70)
        return self._result("hbase.district_daily" if daily else "hbase.district_15min", rows, date)

    async def city_scan(self, date, *, daily=False, slot=None):
        record = {"date": date, "daily": daily}
        if slot is not None:
            record["slot"] = slot
        await self._record("hbase", **record)
        sql = ("SELECT * FROM ads_kpi WHERE date=?" if daily else
               """SELECT date, slot, sum(charge_load_kw) charge_load_kw,
                  count(*) grid_count, sum(missing_power) missing_count
                  FROM dws_panel WHERE date=? GROUP BY slot ORDER BY slot""")
        rows = self._rows(sql, (date,))
        if slot is not None:
            try:
                rows = [row for row in rows if int(row.get("slot") or 0) == int(slot)]
            except (TypeError, ValueError):
                rows = []
        if rows and self.scenario == "duplicate":
            rows[-1] = rows[0]
        if rows and self.scenario == "missing_slot" and slot is None:
            rows.pop(70)
        return self._result("hbase.city_daily" if daily else "hbase.city_15min", rows, date)

    async def grid_scan(self, grid_id, date, *, slot=None):
        await self._record("hbase", grid_id=grid_id, date=date, slot=slot)
        sql = (
            "SELECT p.date, p.slot, p.grid_id, g.district, g.street, p.charge_load_kw, "
            "p.charge_load_kw * 0.25 AS energy_kwh, "
            "p.veh_count, p.charging_veh_count, p.capacity_kw, "
            "CASE WHEN p.capacity_kw > 0 THEN p.charge_load_kw / p.capacity_kw END AS load_ratio, "
            "p.missing_power, p.missing_vehicle, p.missing_pile "
            "FROM dws_panel p JOIN dim_grid g ON p.grid_id = g.grid_id "
            "WHERE p.grid_id = ? AND p.date = ?"
        )
        params: list[Any] = [grid_id, date]
        if slot is not None:
            sql += " AND p.slot = ?"
            params.append(int(slot))
        rows = self._rows(sql + " ORDER BY p.slot", tuple(params), limit=96)
        return self._result("hbase.grid_15min", rows, date)

    def _scope(self, filters):
        keys = [k for k in ("district", "street", "grid_id") if filters.get(k)]
        return "".join(f" AND {k}=?" for k in keys), tuple(filters[k] for k in keys)

    async def realtime_read(self, kind, filters=None):
        filters = filters or {}
        await self._record("realtime", kind=kind, filters=filters)
        if kind != "rules" and filters.get("date") not in (None, DAY):
            return self._result("realtime.rt_grid_15min", [], filters["date"])
        suffix, values = self._scope(filters)
        scope = {k: filters[k] for k in ("district", "street", "grid_id") if filters.get(k)}
        slot = 96 if self.scenario == "midnight" else 79
        latest = slot
        if filters.get("slot") is not None:
            if not 1 <= int(filters["slot"]) <= slot:
                return self._result("realtime.rt_grid_15min", [])
            slot = int(filters["slot"])
        rows = []
        if kind == "rules":
            rows = [{"rule_id": "R-OVERLOAD", "threshold": .05}]
        elif kind != "alerts":
            for k in range(max(1, slot - (3 if kind == "timeseries" else 0)), slot + 1):
                row = self._rows("""SELECT sum(charge_load_kw) charge_load_kw, count(*) grid_count,
                    count(charge_load_kw) observed_count, sum(missing_power) missing_count,
                    sum(missing_power) missing_power_count, sum(missing_vehicle) missing_vehicle_count,
                    count(veh_count) observed_vehicle_count, count(charging_veh_count) observed_charging_count,
                    sum(veh_count) veh_count, sum(charging_veh_count) charging_veh_count
                    FROM dws_panel JOIN dim_grid USING(grid_id) WHERE date=? AND slot=?""" + suffix,
                                 (DAY, k, *values))[0]
                if not row["grid_count"]:
                    continue
                start = datetime.fromisoformat(DAY + "T00:00:00+08:00") + timedelta(minutes=15 * (k - 1))
                end = (start + timedelta(minutes=15)).isoformat()
                state = "review" if k < latest else ("stale" if self.scenario == "stale" else "running")
                rows.append(dict(row, date=DAY, slot=k, window_start=start.isoformat(), window_end=end,
                                 updated_at=end, stale=state == "stale", unit="kW", stream_state=state, run_id="sample",
                                 completed=self.scenario != "pending", **scope))
        return self._result("realtime.rt_grid_15min", rows)

    async def forecast_read(self, kind, filters=None):
        filters = filters or {}
        await self._record("forecast", kind=kind, filters=filters)
        date = filters.get("date") or DAY
        if date != DAY or self.scenario == "no_forecast":
            return self._result("forecast.ads_forecast", [], date)
        slot = int(filters.get("slot") or filters.get("from_slot") or 1)
        length = int(filters.get("horizon") or (96 if kind == "series" and not filters.get("slot") else 1))
        if not 1 <= slot <= 96 or not 1 <= length <= 96:
            raise ValueError("预测时段无效")
        suffix, values = self._scope(filters)
        if kind == "rules":
            rows = [{"rule_id": "F-OVERLOAD", "threshold": .90}]
        elif kind == "overview":
            rows = []
        else:
            dims = "grid_id,district,street," if kind != "series" else ""
            blind = filters.get("experiment") == "blind"
            pred = "(slot*7 + veh_count*3)%170 + 20" if not blind else "(slot*5 + veh_count*2)%160 + 21"
            rows = self._rows(f"""SELECT date, slot, {dims} sum(capacity_kw) capacity_kw,
                sum(charge_load_kw) actual_kw, sum({pred}) predicted_charge_load_kw,
                count(charge_load_kw) valid_count, count(*) expected_count,
                sum(CASE WHEN charge_load_kw IS NOT NULL THEN {pred} END) paired_predicted_kw
                FROM dws_panel JOIN dim_grid USING(grid_id) WHERE date=? AND slot BETWEEN ? AND ?"""
                + suffix + f" GROUP BY {dims}slot ORDER BY slot", (date, slot, slot + length - 1, *values))
            issue = datetime.fromisoformat(date + "T00:00:00+08:00") + timedelta(minutes=0 if blind else (slot - 2) * 15)
            for row in rows:
                if self.scenario == "overload" or row["slot"] == 82:
                    row["predicted_charge_load_kw"] = row["capacity_kw"] * .95
                    row["paired_predicted_kw"] = row["predicted_charge_load_kw"]
                if kind == "series":
                    from app.services.forecast.evaluation import point
                    row.update(point(row["slot"], row["actual_kw"], row["paired_predicted_kw"], None,
                                     row["predicted_charge_load_kw"], row["valid_count"], row["expected_count"], 0, 0))
                    row["predicted_charge_load_kw"] = row["predicted_kw"]
                else:
                    for key in ("valid_count", "expected_count", "paired_predicted_kw"):
                        row.pop(key)
                row.update(target_date=date, target_slot=row["slot"], horizon=row["slot"] - slot + 1,
                           model_name="sample_blind" if blind else "sample", experiment="blind" if blind else "rolling",
                           batch_id="sample-20260907", issued_at=issue.isoformat(), placeholder=False,
                           overload_threshold=.9,
                           predicted_kw=row["predicted_charge_load_kw"])
        return self._result("forecast.ads_forecast", rows, date)


class DevelopmentPorts:
    """Choose each port at startup, never retry a failed real query against samples."""

    version = SOURCE_SEMANTICS_VERSION

    def __init__(self, settings):
        from app.agents.hive.mysql_ro import AgentPorts

        self.sources = settings.sample_sources
        self.real = AgentPorts(settings=settings)
        self.sample = SamplePorts(settings.chat_sample_scenario, {"hive": .18, "forecast": .32})
        self.calls = self.sample.calls
        self.grid_get = self._port("hbase").grid_get
        self.street_scan = self._port("hbase").street_scan
        self.grid_scan = self._port("hbase").grid_scan
        self.forecast_read = self._port("forecast").forecast_read
        self.realtime_read = self._port("realtime").realtime_read

    def _port(self, source):
        return self.sample if source in self.sources else self.real

    async def prewarm_hbase(self, timeout_s: float = 5.0):
        warm = getattr(self.real, "prewarm_hbase", None)
        if callable(warm):
            return await warm(timeout_s)
        return {"ok": False, "reason": "unsupported", "connect_ms": 0.0, "elapsed_ms": 0.0}

    async def select(self, engine, sql, params=(), *, timeout_s=10, limit=500):
        return await self._port(engine).select(engine, sql, params, timeout_s=timeout_s, limit=limit)
