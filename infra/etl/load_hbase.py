"""Load serving data into local HBase (Role B): cpw:street_15min / cpw:street_daily / cpw:grid_latest.

Prereqs (already documented in docs/runbook.md):
- local HBase container running (`docker compose --profile hbase up -d hbase`, Thrift 9090)
- namespace `cpw` created once:
    echo "create_namespace 'cpw'" | docker compose exec -T hbase /hbase-2.1.3/bin/hbase shell -n

Usage (from repo root, venv with happybase + thrift):
    .\\.venv\\Scripts\\python.exe infra\\etl\\load_hbase.py
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"
for _p in (str(REPO_ROOT), str(BACKEND_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from app.config import get_settings  # noqa: E402
from app.data_sources.mysql_repo import MySQLRepository  # noqa: E402


def _s(v) -> str:
    if v is None:
        return ""
    return str(v)


def _ensure_tables(conn) -> None:
    for t in ("cpw:street_15min", "cpw:street_daily", "cpw:grid_latest"):
        if t.encode() not in conn.tables():
            conn.create_table(t, {"d": {}})
            print(f"[hbase] created table {t}", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default=None)
    ap.add_argument("--port", type=int, default=None)
    args = ap.parse_args()
    try:
        import happybase  # type: ignore
    except Exception as exc:  # noqa: BLE001
        raise SystemExit("需要 happybase 与 thrift：pip install happybase thrift") from exc

    settings = get_settings()
    host = args.host or settings.hbase_thrift_host
    port = args.port or settings.hbase_thrift_port
    repo = MySQLRepository(settings=settings, readonly=False)
    t0 = time.time()
    conn = happybase.Connection(host, port=int(port), timeout=30000)
    conn.open()
    try:
        _ensure_tables(conn)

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
        t_daily = conn.table("cpw:street_daily")
        with t_daily.batch(batch_size=500) as b:
            for r in daily_rows:
                key = f"{r['district']}|{r['street']}|{r['date']}".encode("utf-8")
                energy = float(r["energy_kwh"] or 0)
                b.put(key, {
                    "d:date": _s(r["date"]), "d:district": _s(r["district"]), "d:street": _s(r["street"]),
                    "d:energy_kwh": _s(energy), "d:pile_count": _s(r["pile_count"]),
                    "d:piles": _s(r["pile_count"]), "d:capacity_kw": _s(r["capacity_kw"]),
                    "d:load_ratio": _s(r["load_ratio"]), "d:load_avg": _s(round(energy / 24.0, 4)),
                    "d:load_peak": _s(r["load_peak"]), "d:veh_day": _s(r["veh_day"]),
                    "d:chg_day": _s(r["chg_day"]),
                })
        print(f"[hbase] cpw:street_daily rows={len(daily_rows)} elapsed={time.time()-t0:.1f}s", flush=True)

        street_15 = repo.fetch_all(
            "SELECT p.date, g.district, g.street, p.slot,"
            " SUM(p.charge_load_kw) AS charge_load, SUM(p.station_load_kw) AS station_load,"
            " SUM(p.pv_gen_kw) AS pv_gen, SUM(p.veh_count) AS num_vehicle,"
            " SUM(p.charging_veh_count) AS num_charging, SUM(p.pile_occupied) AS pile_occupied,"
            " SUM(p.capacity_kw) AS capacity_kw"
            " FROM dws_panel p JOIN dim_grid g ON g.grid_id=p.grid_id"
            " GROUP BY p.date, g.district, g.street, p.slot"
            " ORDER BY p.date, g.district, g.street, p.slot"
        )
        # v1.2 HBase street_15min covers all 226 streets x 7 days x 96 slots (151,872 rows);
        # dws_panel only has piled grids, so fill streets without piled grids with zero rows.
        existing_keys = {
            (str(r["district"]), str(r["street"]), str(r["date"]), int(r["slot"])) for r in street_15
        }
        zero_added = 0
        for drow in daily_rows:
            dd, ss, dt = str(drow["district"]), str(drow["street"]), str(drow["date"])
            for slot in range(1, 97):
                if (dd, ss, dt, slot) not in existing_keys:
                    street_15.append({
                        "date": dt, "district": dd, "street": ss, "slot": slot,
                        "charge_load": 0.0, "station_load": 0.0, "pv_gen": 0.0,
                        "num_vehicle": 0.0, "num_charging": 0.0, "pile_occupied": 0.0,
                        "capacity_kw": 0.0,
                    })
                    zero_added += 1
        print(f"[hbase] street_15min zero-filled streets cells added={zero_added}", flush=True)
        pile_cnt_by_street = {
            (str(r["district"]), str(r["street"])): int(r["pile_count"] or 0)
            for r in repo.fetch_all(
                "SELECT g.district, g.street, COUNT(*) AS pile_count FROM dim_pile_info p"
                " JOIN dim_grid g ON g.grid_id=p.grid_id GROUP BY g.district, g.street"
            )
        }
        t_15 = conn.table("cpw:street_15min")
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
                    "d:pile_cnt": _s(pile_cnt_by_street.get((str(r["district"]), str(r["street"])), 0)),
                })
        print(f"[hbase] cpw:street_15min rows={len(street_15)} elapsed={time.time()-t0:.1f}s", flush=True)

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
        t_grid = conn.table("cpw:grid_latest")
        with t_grid.batch(batch_size=1000) as b:
            for r in grids:
                avg_load = float(r["avg_charge_load_kw"] or 0)
                b.put(str(r["grid_id"]).encode("utf-8"), {
                    "d:date": latest, "d:district": _s(r["district"]), "d:street": _s(r["street"]),
                    "d:xzq_name": _s(r["district"]), "d:jd_name": _s(r["street"]),
                    "d:lng": _s(r["lng"]), "d:lat": _s(r["lat"]),
                    "d:energy_kwh": _s(r["energy_kwh"]), "d:avg_charge_load_kw": _s(avg_load),
                    "d:charge_load": _s(round(avg_load * 96.0, 4)),
                    "d:load_ratio": _s(r["load_ratio"]), "d:veh": _s(r["avg_veh_count"]),
                    "d:chg": _s(r["avg_charging_veh_count"]), "d:avg_veh_count": _s(r["avg_veh_count"]),
                    "d:avg_charging_veh_count": _s(r["avg_charging_veh_count"]),
                    "d:pile_cnt": _s(r["pile_count"]), "d:pile_count": _s(r["pile_count"]),
                    "d:capacity_kw": _s(r["capacity_kw"]), "d:valid_slots": _s(r["valid_slots"]),
                })
        print(f"[hbase] cpw:grid_latest date={latest} rows={len(grids)} elapsed={time.time()-t0:.1f}s", flush=True)
    finally:
        conn.close()
        repo.close()
    print("HBASE LOAD DONE", flush=True)


if __name__ == "__main__":
    main()
