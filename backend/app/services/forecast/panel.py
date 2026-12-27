"""Read the course DWS data into explicit [time, piled grid, channel] arrays."""

from pathlib import Path

import numpy as np
from pymysql.cursors import SSCursor

from app.data_sources.mysql_repo import MySQLRepository

DAYS = tuple(f"2026-09-{d:02d}" for d in range(1, 8))
SLOTS = 96
LOAD, CARS, OCCUPIED, TRAFFIC = range(4)
ROOT = Path(__file__).resolve().parents[4]
WORK = ROOT / "tmp" / "forecast"


def profiles(db):
    rows = db.fetch_all(
        """SELECT d.grid_id, d.district, d.street, d.lng, d.lat, a.capacity_kw, a.pile_count
           FROM dim_grid d JOIN ads_grid_heatmap a ON a.grid_id=d.grid_id
           WHERE a.date=%s AND a.pile_count>0 ORDER BY d.grid_id""", (DAYS[0],)
    )
    if len(rows) != 5000:
        raise ValueError(f"预期 5000 个有桩网格，实际 {len(rows)}，请先导入七天历史数据")
    return rows


def read_day(db, ids, date):
    # Keep original DWS rows intact. Availability flags apply to their own channels.
    index = {g: i for i, g in enumerate(ids)}
    values = np.full((SLOTS, len(ids), 4), np.nan, dtype=np.float64)
    seen = np.zeros(values.shape[:2], dtype=bool)
    with db._connect() as conn, conn.cursor(SSCursor) as cursor:
        cursor.execute(
            """SELECT slot,grid_id,
               IF(missing_power OR dirty,NULL,charge_load_kw),
               IF(missing_vehicle,NULL,charging_veh_count),
               IF(missing_pile OR dirty,NULL,pile_occupied),
               IF(missing_vehicle,NULL,veh_count)
               FROM dws_panel WHERE date=%s""", (date,)
        )
        for slot, grid, load, cars, occupied, traffic in cursor:
            i = index[grid]
            values[slot - 1, i] = load, cars, occupied, traffic
            seen[slot - 1, i] = True
    if not seen.all():
        raise ValueError(f"{date} 缺少网格时段骨架，请重新导入 dws_panel")
    values[~np.isfinite(values) | (values < 0)] = np.nan
    return values


def prepare(db, rows, date, reuse=False):
    WORK.mkdir(parents=True, exist_ok=True)
    path = WORK / f"{date}.npz"
    ids = np.array([r["grid_id"] for r in rows])
    if reuse and path.exists():
        with np.load(path, allow_pickle=False) as cached:
            if np.array_equal(ids, cached["ids"]):
                return cached["values"]
    values = read_day(db, ids, date)
    print(date, "有效负荷样本", np.isfinite(values[..., LOAD]).sum(), flush=True)
    temp = path.with_suffix(".part.npz")
    np.savez(temp, ids=ids, values=values)
    temp.replace(path)
    return values


if __name__ == "__main__":
    repo = MySQLRepository(readonly=True)
    try:
        grids = profiles(repo)
        for day in DAYS[:-1]:
            prepare(repo, grids, day)
    finally:
        repo.close()
