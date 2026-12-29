"""Local-only P2 checks using the seven original power partitions, never a live engine."""
from __future__ import annotations

import hashlib
import sqlite3
import tempfile
from pathlib import Path

from app.agents.local_ports import SamplePorts

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "01-数据"
DAYS = [f"2026-09-{day:02d}" for day in range(1, 8)]


def _build(db: sqlite3.Connection, grid_file: Path, partitions: list[Path]) -> None:
    import numpy as np
    import pandas as pd

    grid = pd.read_csv(grid_file, usecols=["grid_id", "xzq_name", "jd_name"]).rename(
        columns={"xzq_name": "district", "jd_name": "street"}
    ).set_index("grid_id", verify_integrity=True)
    if grid.isna().any().any() or len(grid) != 28_110:
        raise ValueError("网格维表缺少区域信息或数量与项目快照不符。")
    grid.to_sql("dim_grid", db)
    # Keep grid totals for independent reference SQL; no synthetic sample rows
    # or unrelated metrics are available from this snapshot.
    for day, path in zip(DAYS, partitions, strict=True):
        observed = np.zeros((len(grid), 96), dtype=bool)
        totals = np.zeros(len(grid))
        with pd.read_csv(path, usecols=["grid_id", "data_date", "slot", "charge_load"],
                         dtype={"slot": "int16"}, chunksize=50_000) as chunks:
            for chunk in chunks:
                if not chunk.data_date.eq(day).all() or not chunk.slot.between(1, 96).all():
                    raise ValueError(f"{day} 网侧日期或时段异常。")
                power = chunk.dropna(subset=["charge_load"]).drop_duplicates(["grid_id", "slot"], keep="first")
                positions = grid.index.get_indexer(power.grid_id)
                if (positions < 0).any():
                    raise ValueError(f"{day} 网侧存在未知网格。")
                slots = power.slot.to_numpy() - 1
                first = ~observed[positions, slots]
                observed[positions, slots] = True
                np.add.at(totals, positions[first], power.charge_load.to_numpy()[first] * .25)
        daily = grid.assign(date=day, energy_kwh=totals).loc[observed.any(axis=1)]
        daily[["date", "energy_kwh"]].to_sql("ads_grid_heatmap", db, if_exists="append")
        for table, fields in (
            ("ads_kpi", ["date"]),
            ("ads_district_supply", ["date", "district"]),
            ("ads_street_daily", ["date", "district", "street"]),
        ):
            report = daily.groupby(fields).energy_kwh.sum(min_count=1)
            report.to_sql(table, db, if_exists="append")


class _SnapshotPorts(SamplePorts):
    """Use the SamplePorts read-only query path against a separate database."""

    def __init__(self, path: Path):
        super().__init__()
        self.db.close()
        self.db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA query_only=ON")
        self.version = path.stem

    def _result(self, port, rows, date=DAYS[-1], limit=500):
        return super()._result(f"snapshot.{port}", rows, date, limit)


def make_snapshot_ports() -> SamplePorts:
    """Cache only derived tables under tmp. Missing input always fails before opening the cache."""
    grid = DATA / "dim" / "sh_grid_500m.csv"
    partitions = [DATA / "ods" / "power" / ("dt=" + day.replace("-", "")) / "power_15min.csv" for day in DAYS]
    signature = hashlib.sha256(Path(__file__).read_bytes())
    for path in [grid, *partitions]:
        stat = path.stat()
        signature.update(f"{path.name}:{stat.st_size}:{stat.st_mtime_ns}".encode())
    destination = ROOT / "tmp" / f"p2-snapshot-{signature.hexdigest()[:16]}.sqlite"
    destination.parent.mkdir(exist_ok=True)
    if not destination.exists():
        with tempfile.TemporaryDirectory(dir=destination.parent) as directory:
            temp = Path(directory) / "snapshot.sqlite"
            db = sqlite3.connect(temp)
            try:
                _build(db, grid, partitions)
            finally:
                db.close()
            if not destination.exists():
                temp.replace(destination)
    return _SnapshotPorts(destination)
