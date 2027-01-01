"""Load serving data into local HBase, including the optional cpw:grid_15min projection.

Prereqs (already documented in docs/runbook.md):
- local HBase 2.6.6 container running (`docker compose --profile hbase up -d hbase`, Thrift 9090);
  the entrypoint auto-creates namespace `cpw` and starts Thrift on 9090 (see infra/hbase/entrypoint.sh)

Usage (from repo root, venv with happybase + thrift):
    .\\.venv\\Scripts\\python.exe infra\\etl\\load_hbase.py
"""

from __future__ import annotations

import argparse
import sys
import time
from contextlib import nullcontext
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"
for _p in (str(REPO_ROOT), str(BACKEND_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from app.config import get_settings  # noqa: E402
from app.data_sources.hbase_repo import normalize_grid_observation  # noqa: E402
from app.data_sources.mysql_repo import MySQLRepository  # noqa: E402
from infra.etl.coverage_manifest import loading  # noqa: E402


def _s(v) -> str:
    if v is None:
        return ""
    return str(v)


def _grid_15min_cells(row: dict) -> tuple[bytes, dict[str, str]]:
    # Write every selected column, including empty cells, to clear obsolete values on reload.
    key = f"{row['grid_id']}|{row['date']}|{int(row['slot']):02d}".encode("utf-8")
    return key, {"d:" + name: _s(value) for name, value in normalize_grid_observation(row).items()}


def _ensure_tables(conn, namespace) -> None:
    for name in ("street_15min", "street_daily", "grid_latest", "grid_15min",
                 "city_15min", "city_daily", "district_15min", "district_daily"):
        t = f"{namespace}:{name}"
        if t.encode() not in conn.tables():
            conn.create_table(t, {"d": {}})
            print(f"[hbase] created table {t}", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default=None)
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--with-grid-15min", action="store_true",
                    help="also load cpw:grid_15min from dws_panel (large table; optional)")
    ap.add_argument("--grid-15min-grid", default="", help="limit grid_15min loading to one grid_id")
    args = ap.parse_args()
    settings = get_settings()
    host = args.host or settings.hbase_thrift_host
    port = args.port or settings.hbase_thrift_port
    # A manually overridden destination does not certify the serving endpoint.
    configured = (host, port) == (settings.hbase_thrift_host, settings.hbase_thrift_port)
    with loading("hbase") if configured else nullcontext():
        _load(args, settings, host, port)


def _load(args, settings, host, port):
    try:
        import happybase  # type: ignore
    except Exception as exc:  # noqa: BLE001
        raise SystemExit("需要 happybase 与 thrift：pip install happybase thrift") from exc

    repo = MySQLRepository(settings=settings, readonly=False)
    t0 = time.time()
    conn = happybase.Connection(host, port=int(port), timeout=30000)
    conn.open()
    try:
        namespace = settings.hbase_namespace
        _ensure_tables(conn, namespace)

        # ---- street_daily + street_15min (7 days x 226 streets x 96 slots)
        daily_rows = repo.fetch_all(
            "SELECT d.date, d.district, d.street, d.energy_kwh, d.pile_count, d.capacity_kw, d.load_ratio,"
            " s.load_peak, s.veh_day, s.chg_day FROM ads_street_daily d"
            " LEFT JOIN (SELECT date, district, street, MAX(charge_load) AS load_peak,"
            " SUM(veh_count) AS veh_day, SUM(charging_veh_count) AS chg_day FROM ("
            "   SELECT p.date, g.district, g.street, p.slot,"
            "     SUM(p.charge_load_kw) AS charge_load, SUM(p.veh_count) AS veh_count,"
            "     SUM(p.charging_veh_count) AS charging_veh_count"
            "   FROM dws_panel p JOIN dim_grid g ON g.grid_id=p.grid_id"
            "   GROUP BY p.date, g.district, g.street, p.slot) x"
            " GROUP BY date, district, street) s"
            " ON s.date=d.date AND s.district=d.district AND s.street=d.street"
            " ORDER BY d.date, d.district, d.street"
        )
        t_daily = conn.table(f"{namespace}:street_daily")
        with t_daily.batch(batch_size=500) as b:
            for r in daily_rows:
                key = f"{r['district']}|{r['street']}|{r['date']}".encode("utf-8")
                energy = float(r["energy_kwh"]) if r["energy_kwh"] is not None else None
                b.put(key, {
                    "d:date": _s(r["date"]), "d:district": _s(r["district"]), "d:street": _s(r["street"]),
                    "d:energy_kwh": _s(energy), "d:pile_count": _s(r["pile_count"]),
                    "d:piles": _s(r["pile_count"]), "d:capacity_kw": _s(r["capacity_kw"]),
                    "d:load_ratio": _s(r["load_ratio"]), "d:load_avg": _s(round(energy / 24.0, 4) if energy is not None else None),
                    "d:load_peak": _s(r["load_peak"]), "d:veh_day": _s(r["veh_day"]),
                    "d:chg_day": _s(r["chg_day"]),
                })
        print(f"[hbase] cpw:street_daily rows={len(daily_rows)} elapsed={time.time()-t0:.1f}s", flush=True)

        street_15 = repo.fetch_all(
            "SELECT p.date, g.district, g.street, p.slot,"
            " SUM(p.charge_load_kw) AS charge_load, SUM(p.station_load_kw) AS station_load,"
            " SUM(p.pv_gen_kw) AS pv_gen, SUM(p.veh_count) AS num_vehicle,"
            " SUM(p.charging_veh_count) AS num_charging, SUM(p.pile_occupied) AS pile_occupied,"
            " SUM(p.capacity_kw) AS capacity_kw, COUNT(*) AS grid_count, SUM(p.missing_power) AS missing_count"
            " FROM dws_panel p JOIN dim_grid g ON g.grid_id=p.grid_id"
            " GROUP BY p.date, g.district, g.street, p.slot"
            " ORDER BY p.date, g.district, g.street, p.slot"
        )
        # v1.2 HBase street_15min covers all 226 streets x 7 days x 96 slots (151,872 rows);
        # Keep the 96 slots for streets outside the panel without inventing measurements.
        existing_keys = {
            (str(r["district"]), str(r["street"]), str(r["date"]), int(r["slot"])) for r in street_15
        }
        empty_added = 0
        for drow in daily_rows:
            dd, ss, dt = str(drow["district"]), str(drow["street"]), str(drow["date"])
            for slot in range(1, 97):
                if (dd, ss, dt, slot) not in existing_keys:
                    street_15.append({
                        "date": dt, "district": dd, "street": ss, "slot": slot,
                        "charge_load": None, "station_load": None, "pv_gen": None,
                        "num_vehicle": None, "num_charging": None, "pile_occupied": None,
                        "capacity_kw": 0.0, "grid_count": 0, "missing_count": 0,
                    })
                    empty_added += 1
        print(f"[hbase] street_15min empty street cells added={empty_added}", flush=True)
        pile_cnt_by_street = {
            (str(r["district"]), str(r["street"])): int(r["pile_count"] or 0)
            for r in repo.fetch_all(
                "SELECT g.district, g.street, COUNT(*) AS pile_count FROM dim_pile_info p"
                " JOIN dim_grid g ON g.grid_id=p.grid_id GROUP BY g.district, g.street"
            )
        }
        t_15 = conn.table(f"{namespace}:street_15min")
        with t_15.batch(batch_size=1000) as b:
            for r in street_15:
                # date may be datetime.date -> str
                key = f"{r['district']}|{r['street']}|{r['date']}|{int(r['slot']):02d}".encode("utf-8")
                b.put(key, {
                    "d:date": _s(r["date"]), "d:district": _s(r["district"]), "d:street": _s(r["street"]),
                    "d:slot": _s(r["slot"]), "d:charge_load": _s(r["charge_load"]),
                    "d:station_load": _s(r["station_load"]), "d:pv_gen": _s(r["pv_gen"]),
                    "d:num_vehicle": _s(r["num_vehicle"]), "d:num_charging": _s(r["num_charging"]),
                    "d:pile_occupied": _s(r["pile_occupied"]), "d:capacity_kw": _s(r["capacity_kw"]),
                    "d:grid_count": _s(r["grid_count"]), "d:missing_count": _s(r["missing_count"]),
                    "d:pile_cnt": _s(pile_cnt_by_street.get((str(r["district"]), str(r["street"])), 0)),
                })
        print(f"[hbase] cpw:street_15min rows={len(street_15)} elapsed={time.time()-t0:.1f}s", flush=True)

        # ---- district_15min + city_15min (16 districts / city x 7 days x 96 slots)
        district_15 = repo.fetch_all(
            "SELECT p.date, g.district, p.slot,"
            " SUM(p.charge_load_kw) AS charge_load, SUM(p.station_load_kw) AS station_load,"
            " SUM(p.pv_gen_kw) AS pv_gen, SUM(p.veh_count) AS num_vehicle,"
            " SUM(p.charging_veh_count) AS num_charging, SUM(p.pile_occupied) AS pile_occupied,"
            " SUM(p.capacity_kw) AS capacity_kw, COUNT(*) AS grid_count,"
            " SUM(p.missing_power) AS missing_count"
            " FROM dws_panel p JOIN dim_grid g ON p.grid_id = g.grid_id"
            " GROUP BY p.date, g.district, p.slot"
            " ORDER BY p.date, g.district, p.slot"
        )
        t_district15 = conn.table(f"{namespace}:district_15min")
        with t_district15.batch(batch_size=1000) as b:
            for r in district_15:
                key = f"{r['district']}|{_s(r['date'])}|{int(r['slot']):02d}".encode("utf-8")
                b.put(key, {
                    "d:date": _s(r["date"]), "d:district": _s(r["district"]),
                    "d:slot": _s(r["slot"]), "d:charge_load": _s(r["charge_load"]),
                    "d:station_load": _s(r["station_load"]), "d:pv_gen": _s(r["pv_gen"]),
                    "d:num_vehicle": _s(r["num_vehicle"]), "d:num_charging": _s(r["num_charging"]),
                    "d:pile_occupied": _s(r["pile_occupied"]), "d:capacity_kw": _s(r["capacity_kw"]),
                    "d:grid_count": _s(r["grid_count"]), "d:missing_count": _s(r["missing_count"]),
                })
        print(f"[hbase] cpw:district_15min rows={len(district_15)} elapsed={time.time()-t0:.1f}s", flush=True)

        city_15 = repo.fetch_all(
            "SELECT p.date, p.slot,"
            " SUM(p.charge_load_kw) AS charge_load, SUM(p.station_load_kw) AS station_load,"
            " SUM(p.pv_gen_kw) AS pv_gen, SUM(p.veh_count) AS num_vehicle,"
            " SUM(p.charging_veh_count) AS num_charging, SUM(p.pile_occupied) AS pile_occupied,"
            " SUM(p.capacity_kw) AS capacity_kw, COUNT(*) AS grid_count,"
            " SUM(p.missing_power) AS missing_count"
            " FROM dws_panel p GROUP BY p.date, p.slot ORDER BY p.date, p.slot"
        )
        city_fields = ("charge_load", "station_load", "pv_gen", "num_vehicle", "num_charging",
                       "pile_occupied", "capacity_kw", "grid_count", "missing_count")
        t_city15 = conn.table(f"{namespace}:city_15min")
        with t_city15.batch(batch_size=1000) as b:
            for r in city_15:
                key = f"{_s(r['date'])}|{int(r['slot']):02d}".encode("utf-8")
                b.put(key, {
                    "d:date": _s(r["date"]), "d:slot": _s(r["slot"]),
                    **{f"d:{field}": _s(r[field]) for field in city_fields},
                })
        print(f"[hbase] cpw:city_15min rows={len(city_15)} elapsed={time.time()-t0:.1f}s", flush=True)

        kpi_rows = repo.fetch_all("SELECT * FROM ads_kpi ORDER BY date")
        t_city_daily = conn.table(f"{namespace}:city_daily")
        with t_city_daily.batch(batch_size=100) as b:
            for r in kpi_rows:
                b.put(_s(r["date"]).encode("utf-8"), {"d:" + k: _s(v) for k, v in r.items()})
        print(f"[hbase] cpw:city_daily rows={len(kpi_rows)} elapsed={time.time()-t0:.1f}s", flush=True)

        supply_rows = repo.fetch_all("SELECT * FROM ads_district_supply ORDER BY date, district")
        t_district_daily = conn.table(f"{namespace}:district_daily")
        with t_district_daily.batch(batch_size=200) as b:
            for r in supply_rows:
                key = f"{r['district']}|{_s(r['date'])}".encode("utf-8")
                b.put(key, {"d:" + k: _s(v) for k, v in r.items()})
        print(f"[hbase] cpw:district_daily rows={len(supply_rows)} elapsed={time.time()-t0:.1f}s", flush=True)

        # ---- grid_latest: last day (2026-09-07) 28,110 snapshot
        latest_date_row = repo.fetch_one("SELECT MAX(date) AS d FROM ads_grid_heatmap")
        latest = str(latest_date_row["d"])
        grids = repo.fetch_all(
            "SELECT h.grid_id, h.energy_kwh, h.avg_charge_load_kw, h.load_ratio, h.avg_veh_count,"
            " h.avg_charging_veh_count, h.pile_count, h.capacity_kw, h.valid_slots,"
            " g.district, g.street, g.lng, g.lat"
            " FROM ads_grid_heatmap h JOIN dim_grid g ON g.grid_id=h.grid_id WHERE h.date=%s ORDER BY h.grid_id",
            (latest,),
        )
        t_grid = conn.table(f"{namespace}:grid_latest")
        with t_grid.batch(batch_size=1000) as b:
            for r in grids:
                avg_load = float(r["avg_charge_load_kw"]) if r["avg_charge_load_kw"] is not None else None
                b.put(str(r["grid_id"]).encode("utf-8"), {
                    "d:date": latest, "d:district": _s(r["district"]), "d:street": _s(r["street"]),
                    "d:xzq_name": _s(r["district"]), "d:jd_name": _s(r["street"]),
                    "d:lng": _s(r["lng"]), "d:lat": _s(r["lat"]),
                    "d:energy_kwh": _s(r["energy_kwh"]), "d:avg_charge_load_kw": _s(avg_load),
                    "d:charge_load": _s(round(avg_load * 96.0, 4) if avg_load is not None else None),
                    "d:load_ratio": _s(r["load_ratio"]), "d:veh": _s(r["avg_veh_count"]),
                    "d:chg": _s(r["avg_charging_veh_count"]), "d:avg_veh_count": _s(r["avg_veh_count"]),
                    "d:avg_charging_veh_count": _s(r["avg_charging_veh_count"]),
                    "d:pile_cnt": _s(r["pile_count"]), "d:pile_count": _s(r["pile_count"]),
                    "d:capacity_kw": _s(r["capacity_kw"]), "d:valid_slots": _s(r["valid_slots"]),
                })
        print(f"[hbase] cpw:grid_latest date={latest} rows={len(grids)} elapsed={time.time()-t0:.1f}s", flush=True)

        if args.with_grid_15min:
            import pymysql
            from pymysql.cursors import SSDictCursor

            ro = pymysql.connect(
                host=settings.mysql_host, port=int(settings.mysql_port),
                user=settings.mysql_ro_user, password=settings.mysql_ro_password,
                database=settings.mysql_database, charset="utf8mb4", cursorclass=SSDictCursor,
            )
            try:
                sql = (
                    "SELECT p.date, p.slot, p.grid_id, g.district, g.street, p.charge_load_kw, "
                    "p.station_load_kw, p.pv_gen_kw, p.charge_load_kw * 0.25 AS energy_kwh, "
                    "p.veh_count, p.charging_veh_count, p.pile_occupied, p.capacity_kw, "
                    "CASE WHEN p.capacity_kw > 0 THEN p.charge_load_kw / p.capacity_kw END AS load_ratio, "
                    "p.missing_power, p.missing_vehicle, p.missing_pile "
                    "FROM dws_panel p JOIN dim_grid g ON p.grid_id = g.grid_id"
                )
                params: tuple = ()
                if args.grid_15min_grid:
                    sql += " WHERE p.grid_id = %s"
                    params = (args.grid_15min_grid,)
                sql += " ORDER BY p.date, p.grid_id, p.slot"
                t_grid15 = conn.table(f"{namespace}:grid_15min")
                count15 = 0
                with ro.cursor() as cur:
                    cur.execute(sql, params)
                    with t_grid15.batch(batch_size=1000) as b:
                        for r in cur:
                            b.put(*_grid_15min_cells(r))
                            count15 += 1
                print(f"[hbase] cpw:grid_15min rows={count15} elapsed={time.time()-t0:.1f}s", flush=True)
            finally:
                ro.close()
        else:
            print("[hbase] cpw:grid_15min skipped (pass --with-grid-15min to load; large table)", flush=True)
    finally:
        conn.close()
        repo.close()
    print("HBASE LOAD DONE", flush=True)


if __name__ == "__main__":
    main()
