"""Compare raw ODS traffic with three guarded SELECTs for REG-C1 and REG-C2.

Run from the repository root with the project Python environment
    python -B docs/p2-redesign/experiments/traffic_ods.py

Only local CSV files and in-memory SQLite are used. No artifact is written.
"""
from __future__ import annotations

from collections import Counter
from contextlib import closing
import csv
import math
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "backend"))

from app.agents.guard import validate_sql_ast
from app.data_sources.path_resolver import resolve_ods_file

DATA = ROOT / "01-数据"
DAYS = [f"2026-09-{n:02d}" for n in range(1, 8)]
SLOTS = range(1, 97)
PANEL = """
SELECT p.date AS d, p.slot AS s,
       SUM(p.veh_count) AS v, COUNT(p.veh_count) AS valid_n,
       COUNT(p.grid_id) AS row_n, COUNT(DISTINCT p.grid_id) AS grid_n
FROM dws_panel AS p
WHERE p.date BETWEEN :d0 AND :d1 AND p.slot BETWEEN :lo AND :hi
GROUP BY p.date, p.slot
"""
QUERIES = {
    "summary": f"""SELECT COUNT(x.s) AS windows_seen, COUNT(x.v) AS windows_valid,
       SUM(x.v) AS total, SUM(x.valid_n) AS observed,
       SUM(x.row_n) AS row_count, SUM(x.grid_n) AS distinct_cells
FROM ({PANEL}) AS x""",
    "max": f"""SELECT x.d, x.s, x.v, x.valid_n FROM ({PANEL}) AS x
WHERE x.v IS NOT NULL ORDER BY x.v DESC, x.d ASC, x.s ASC LIMIT 1""",
    "min": f"""SELECT x.d, x.s, x.v, x.valid_n FROM ({PANEL}) AS x
WHERE x.v IS NOT NULL ORDER BY x.v ASC, x.d ASC, x.s ASC LIMIT 1""",
}
# Frozen references detect input drift independently of agreement between the two paths.
EXPECTED = {
    "REG-C1": {
        "summary": (96, 96, 20761632, 472837, 480000, 480000),
        "max": ("2026-09-07", 72, 412834, 4969),
        "min": ("2026-09-07", 17, 107144, 4893),
    },
    "REG-C2": {
        "summary": (672, 672, 139209436, 3306179, 3360000, 3360000),
        "max": ("2026-09-04", 73, 414678, 4977),
        "min": ("2026-09-05", 11, 73211, 4448),
    },
}


def piled_grids():
    counts = Counter()
    with (DATA / "dim/grid_pile_profile.csv").open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            counts[row["grid_id"]] += int(row["pile_cnt"])
    grids = {grid for grid, n in counts.items() if n > 0}
    with (DATA / "dim/sh_grid_500m.csv").open(encoding="utf-8-sig", newline="") as f:
        valid = {row["grid_id"] for row in csv.DictReader(f)}
    if len(grids) != 5000 or not grids <= valid:
        raise ValueError(f"Unexpected grid profile: {len(grids)} piled, {len(grids - valid)} invalid")
    return grids


def read_day(day, grids):
    """Keep the first row for each (time, grid, vehicle type) within the scope."""
    path = resolve_ods_file(DATA, "vehicle", day.replace("-", ""))
    times = {f"{day} {(s - 1) // 4:02d}:{(s - 1) % 4 * 15:02d}": s for s in SLOTS}
    seen = set()
    totals = Counter()
    panel = {s: {} for s in SLOTS}
    with path.open(encoding="utf-8-sig", newline="") as f:
        rows = csv.reader(f)
        if next(rows)[:4] != ["start_time_15min", "grid_id", "vehicle_type", "num_vehicle"]:
            raise ValueError(f"Unexpected CSV columns in {path}")
        for row in rows:
            grid = row[1]
            if grid not in grids:
                continue
            slot = times[row[0]]
            key = slot, grid, row[2]
            if key in seen:
                continue
            seen.add(key)
            value = float(row[3])
            if not math.isfinite(value):
                raise ValueError(f"Invalid observation in {path} at CSV line {rows.line_num}")
            totals[slot] += value  # Python reference directly from deduplicated CSV rows.
            cells = panel[slot]
            cells[grid] = cells.get(grid, 0) + value  # Separate grid projection for SQL.
    return totals, panel


def reference(raw, days, grid_count):
    selected = {k: v for k, v in raw.items() if k[0] in days}
    windows = len(days) * len(SLOTS)
    cells = windows * grid_count
    # Exclude all-null windows. A valid zero is still eligible for minimum.
    candidates = [(day, slot, value, n) for (day, slot), (value, n) in selected.items() if n]
    total = sum(r[2] for r in candidates) if candidates else None
    observed = sum(r[3] for r in candidates)
    return {
        "summary": (windows, len(candidates), total, observed, cells, cells),
        "max": min(candidates, key=lambda r: (-r[2], r[0], r[1]), default=None),
        "min": min(candidates, key=lambda r: (r[2], r[0], r[1]), default=None),
    }


def main():
    checked = {}
    for key, statement in QUERIES.items():
        result = validate_sql_ast(statement)
        if not result.allowed:
            raise ValueError(f"{key} failed SQL validation: {result.reason}")
        checked[key] = result.rewritten_sql
    grids = piled_grids()
    ordered = sorted(grids)
    raw = {}
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("CREATE TABLE dws_panel (date TEXT, slot INTEGER, grid_id TEXT, veh_count REAL)")
        for day in DAYS:
            totals, panel = read_day(day, grids)
            for slot in SLOTS:
                raw[day, slot] = totals[slot], len(panel[slot])
            db.executemany(
                "INSERT INTO dws_panel VALUES (?,?,?,?)",
                ((day, slot, g, panel[slot].get(g)) for slot in SLOTS for g in ordered),
            )
            print(day, "observed grid-slots", sum(map(len, panel.values())), flush=True)
        db.commit()
        db.execute("PRAGMA query_only=ON")
        for case, days in [("REG-C1", DAYS[-1:]), ("REG-C2", DAYS)]:
            expected = reference(raw, days, len(grids))
            params = dict(d0=days[0], d1=days[-1], lo=1, hi=96)
            for key, sql in checked.items():
                rows = db.execute(sql, params).fetchall()
                want = [expected[key]] if expected[key] is not None else []
                if rows != want or expected[key] != EXPECTED[case][key]:
                    raise AssertionError(
                        f"{case} {key}: ODS={want}, SQL={rows}, baseline={EXPECTED[case][key]}"
                    )
            print(case, "PASS  ODS = guarded SQL = frozen reference")
            print("  windows, valid windows, total, observed, rows, distinct grid-slots", expected["summary"])
            for key in ("max", "min"):
                day, slot, value, count = expected[key]
                hour, minute = divmod((slot - 1) * 15, 60)
                print(f"  {key} {day} {hour:02d}:{minute:02d} slot={slot} traffic={value:,} valid={count}")


if __name__ == "__main__":
    main()
