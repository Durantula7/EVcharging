#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Read-only parity check: rt_grid_15min (Flink realtime sink) vs offline dws_panel (same window).

Run from the repo root:
    .\\.venv\\Scripts\\python.exe -B infra\\realtime\\verify_replay_parity.py --date 2026-09-07
    .\\.venv\\Scripts\\python.exe -B infra\\realtime\\verify_replay_parity.py --date 2026-09-07 --grid-level

Checks per completed 15-minute window (slot):
  - charge_load_kw, veh_count, charging_veh_count totals (tolerance for float/format rounding)
  - missing_power / missing_vehicle grid counts (must equal offline)
  - optional --grid-level: per-grid load/veh/chg values and missing flags
Exits non-zero if any window mismatches (task book §4.2: "按上述口径聚合后与离线 dws_panel 同窗口一致").
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"
for _p in (str(REPO_ROOT), str(BACKEND_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

SLOT_EXPR = "1 + (HOUR(window_start) * 60 + MINUTE(window_start)) DIV 15"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--date", default="2026-09-07")
    ap.add_argument("--tol-load", type=float, default=0.06)
    ap.add_argument("--tol-veh", type=float, default=0.0001)
    ap.add_argument("--run-id", help="仅核对指定的当前回放运行。未标记的旧快照不能用于指定运行验收")
    ap.add_argument("--grid-level", action="store_true")
    ap.add_argument("--require-complete", action="store_true", help="要求已完成窗口数等于离线窗口数（全天 96）")
    args = ap.parse_args()

    from app.data_sources.mysql_repo import MySQLRepository
    from app.services.realtime.stream import STATE_SQL, StreamCursor

    repo = MySQLRepository(readonly=True)
    try:
        cursor = StreamCursor.read(repo.fetch_all(STATE_SQL))
        if args.run_id and cursor.run_id != args.run_id:
            raise SystemExit("当前运行编号与请求不一致，未核对其他运行。")
        rt_rows = repo.fetch_all(
            f"SELECT window_start, {SLOT_EXPR} AS slot, COUNT(*) AS n,"
            " COUNT(charge_load_kw) AS n_power, COUNT(veh_count) AS n_veh,"
            " COALESCE(SUM(charge_load_kw),0) AS load_kw, COALESCE(SUM(veh_count),0) AS veh,"
            " COALESCE(SUM(charging_veh_count),0) AS chg,"
            " COALESCE(SUM(missing_power),0) AS mp, COALESCE(SUM(missing_vehicle),0) AS mv"
            " FROM rt_grid_15min WHERE DATE(window_start)=%s"
            " GROUP BY window_start ORDER BY window_start",
            (args.date,),
        )
        off_rows = repo.fetch_all(
            "SELECT slot, COUNT(*) AS n, COUNT(charge_load_kw) AS n_power, COUNT(veh_count) AS n_veh,"
            " COALESCE(SUM(charge_load_kw),0) AS load_kw, COALESCE(SUM(veh_count),0) AS veh,"
            " COALESCE(SUM(charging_veh_count),0) AS chg,"
            " COALESCE(SUM(missing_power),0) AS mp, COALESCE(SUM(missing_vehicle),0) AS mv"
            " FROM dws_panel WHERE date=%s GROUP BY slot ORDER BY slot",
            (args.date,),
        )
        off = {int(r["slot"]): r for r in off_rows}
        mismatches = []
        checked = 0
        for r in rt_rows:
            if cursor.run_id and r["window_start"] not in cursor.final:
                continue
            slot = int(r["slot"])
            o = off.get(slot)
            checked += 1
            if o is None:
                mismatches.append({"slot": slot, "window_start": str(r["window_start"]), "reason": "missing in dws_panel"})
                continue
            diff = {
                "load_kw": float(r["load_kw"]) - float(o["load_kw"]),
                "veh": float(r["veh"]) - float(o["veh"]),
                "chg": float(r["chg"]) - float(o["chg"]),
                "n": int(r["n"]) - int(o["n"]),
                "mp": int(r["mp"]) - int(o["mp"]),
                "mv": int(r["mv"]) - int(o["mv"]),
                "power_grids": int(r["n_power"]) - int(o["n_power"]),
                "vehicle_grids": int(r["n_veh"]) - int(o["n_veh"]),
            }
            bad = (
                abs(diff["load_kw"]) > args.tol_load
                or abs(diff["veh"]) > args.tol_veh
                or abs(diff["chg"]) > args.tol_veh
                or diff["n"] != 0
                or diff["mp"] != 0
                or diff["mv"] != 0
                or diff["power_grids"] != 0
                or diff["vehicle_grids"] != 0
            )
            grid_bad = None
            if args.grid_level:
                grow = repo.fetch_one(
                    "SELECT SUM(p.grid_id IS NULL) AS unexpected_grid,"
                    " SUM(CASE WHEN ABS(COALESCE(r.charge_load_kw,-999999)-COALESCE(p.charge_load_kw,-999999)) > %s THEN 1 ELSE 0 END) AS load_mismatch,"
                    " SUM(CASE WHEN ABS(COALESCE(r.veh_count,-999999)-COALESCE(p.veh_count,-999999)) > %s THEN 1 ELSE 0 END) AS veh_mismatch,"
                    " SUM(CASE WHEN ABS(COALESCE(r.charging_veh_count,-999999)-COALESCE(p.charging_veh_count,-999999)) > %s THEN 1 ELSE 0 END) AS chg_mismatch,"
                    " SUM(CASE WHEN COALESCE(r.missing_power,0) <> COALESCE(p.missing_power,0)"
                    "   OR COALESCE(r.missing_vehicle,0) <> COALESCE(p.missing_vehicle,0) THEN 1 ELSE 0 END) AS flag_bad"
                    " FROM rt_grid_15min r LEFT JOIN dws_panel p"
                    "   ON p.date=%s AND p.slot=%s AND p.grid_id=r.grid_id"
                    " WHERE r.window_start=%s",
                    (args.tol_load, args.tol_veh, args.tol_veh, args.date, slot, r["window_start"]),
                ) or {}
                grid_bad = {k: int(v or 0) for k, v in grow.items()}
                bad = bad or any(grid_bad.values())
            if bad:
                mismatches.append({
                    "slot": slot, "window_start": str(r["window_start"]), "diff": diff,
                    **({"grid_mismatch": grid_bad} if grid_bad is not None else {}),
                })
        after = StreamCursor.read(repo.fetch_all(STATE_SQL))
        complete_ok = checked == len(off) == 96 and cursor.finished if args.require_complete else True
        summary = {
            "date": args.date,
            "run_id": cursor.run_id,
            "finished": cursor.finished,
            "run_changed": cursor.run_id != after.run_id,
            "windows_checked": checked,
            "offline_windows": len(off),
            "grid_level": bool(args.grid_level),
            "require_complete": bool(args.require_complete),
            "ok": not mismatches and checked > 0 and complete_ok and cursor.run_id == after.run_id,
            "mismatches": mismatches,
        }
        print(json.dumps(summary, ensure_ascii=False, default=str))
        if not summary["ok"]:
            raise SystemExit(1)
    finally:
        repo.close()


if __name__ == "__main__":
    main()
