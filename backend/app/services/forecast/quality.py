"""Audit physical limits by pile type, without overwriting ODS or DWS."""
from __future__ import annotations

import numpy as np

from .panel import DAYS, SLOTS, WORK, LOAD, OCCUPIED


def source_file(root, domain, date, filename):
    partition = root / "ods" / domain / ("dt=" + date.replace("-", ""))
    matches = list(partition.rglob(filename))
    if len(matches) != 1:
        raise ValueError(f"{partition} 下应有唯一的 {filename}，实际 {len(matches)} 份")
    return matches[0]


def inflated(power, occupied, rating):
    # Measurements are rounded to 0.1 kW. Check each type, never the whole grid's capacity.
    return (occupied > 0) & (power > rating * occupied + 0.5)


def audit(root, date, ids, reuse=False):
    """Return a physical anomaly mask and historical-only grid/pile/vehicle features."""
    import pandas as pd

    path = WORK / f"quality-{date}.npz"
    if reuse and path.exists():
        with np.load(path, allow_pickle=False) as cached:
            if np.array_equal(cached["ids"], ids):
                return cached["invalid"], cached["extras"]

    ratings = pd.read_csv(root / "dim/pile_info.csv", usecols=["pile_type", "rated_power_kw"])
    limits = ratings.groupby("pile_type").rated_power_kw.max().to_dict()
    index = pd.Index(ids)
    invalid = np.zeros((SLOTS, len(ids)), dtype=bool)
    historical = date in DAYS[:4]
    extras = np.full((*invalid.shape, 4 if historical else 0), np.nan, dtype=np.float32)
    for df in pd.read_csv(source_file(root, "pile", date, "charge_15min.csv"), chunksize=40000,
                          usecols=lambda c: c in ("slot", "grid_id", "d") or c.endswith(("_o", "_p"))):
        g = index.get_indexer(df.grid_id)
        if (g < 0).any() or not df.d.eq(date).all():
            raise ValueError(f"{date} 桩侧主键未对齐")
        s = df.slot.to_numpy() - 1
        for kind, rating in limits.items():
            invalid[s, g] |= inflated(df[kind + "_p"].to_numpy(), df[kind + "_o"].to_numpy(), rating)
        if historical:
            extras[s, g, 0] = df.ac_o

    if historical:
        for df in pd.read_csv(source_file(root, "power", date, "power_15min.csv"), chunksize=100000,
                              usecols=["grid_id", "slot", "data_date", "pv_gen", "station_load"]):
            g = index.get_indexer(df.grid_id)
            ok = (g >= 0) & df.data_date.eq(date).to_numpy()
            extras[df.slot.to_numpy()[ok] - 1, g[ok], 1:3] = df.loc[ok, ["pv_gen", "station_load"]].to_numpy()
        # Deduplicate across chunk boundaries. One bit of availability per vehicle class.
        seen = {}
        weighted = np.zeros_like(invalid, dtype=float)
        counts = np.zeros_like(weighted)
        for frame in pd.read_csv(source_file(root, "vehicle", date, "vehicle_15min.csv"), chunksize=120000,
                                 usecols=["start_time_15min", "grid_id", "vehicle_type", "num_vehicle", "avg_soc"]):
            df = frame[frame.grid_id.isin(index)].drop_duplicates(["start_time_15min", "grid_id", "vehicle_type"])
            df = df[df.avg_soc.between(0, 100) & (df.num_vehicle > 0)]
            for kind, group in df.groupby("vehicle_type"):
                if kind not in seen:
                    seen[kind] = np.zeros_like(invalid)
                times = pd.to_datetime(group.start_time_15min, format="%Y-%m-%d %H:%M")
                if not times.dt.normalize().eq(pd.Timestamp(date)).all():
                    raise ValueError(f"{date} 车侧日期未对齐")
                s = (times.dt.hour * 4 + times.dt.minute // 15).to_numpy()
                g = index.get_indexer(group.grid_id)
                ok = ~seen[kind][s, g]
                s, g = s[ok], g[ok]
                seen[kind][s, g] = True
                counts[s, g] += group.num_vehicle.to_numpy()[ok]
                weighted[s, g] += (group.avg_soc * group.num_vehicle).to_numpy()[ok]
        np.divide(weighted, counts, where=counts > 0, out=extras[..., 3])
        extras[invalid] = np.nan
    tmp = path.with_suffix(".part.npz")
    np.savez(tmp, ids=ids, invalid=invalid, extras=extras)
    tmp.replace(path)
    return invalid, extras


def audited_day(db, grids, date, reuse=False):
    from .panel import prepare

    raw = prepare(db, grids, date, reuse)
    mask, extra = audit(db.settings.resolved_raw_data_dir, date, [g["grid_id"] for g in grids], reuse)
    values = raw.copy()
    values[..., LOAD][mask] = np.nan
    values[..., OCCUPIED][mask] = np.nan
    if extra.shape[-1]:
        extra[..., 1:3][~np.isfinite(values[..., LOAD])] = np.nan
    print(date, "超额定功率异常", int(mask.sum()), "可用负荷", int(np.isfinite(values[..., LOAD]).sum()), flush=True)
    return values, extra, raw[..., LOAD]
