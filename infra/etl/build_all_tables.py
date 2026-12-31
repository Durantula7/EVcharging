"""Local offline ETL for Role B (v1.2 §6.1): raw ODS/DIM CSV -> MySQL cpw_app 01~12.

Usage (from repo root, venv):
    .\\.venv\\Scripts\\python.exe infra\\etl\\build_all_tables.py --dates 20260907
    .\\.venv\\Scripts\\python.exe infra\\etl\\build_all_tables.py --dates all
    .\\.venv\\Scripts\\python.exe infra\\etl\\build_all_tables.py --dates 20260907 --skip-dims
    .\\.venv\\Scripts\\python.exe infra\\etl\\build_all_tables.py --dates 20260907 --tables kpi,quality

Design:
- Local Python + pandas (chunk-friendly) ETL; Hive/Spark path can replace this when a
  cluster is available, with the same v1.2 §11 formulas.
- Every date is written idempotently: DELETE date partition rows, then bulk INSERT.
- Audit metrics (numerator/denominator) are stored in ads_quality for traceability.
"""

from __future__ import annotations

import argparse
import math
import sys
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Iterable

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"
for _p in (str(REPO_ROOT), str(BACKEND_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from app.config import get_settings  # noqa: E402
from app.data_sources.mysql_repo import MySQLRepository  # noqa: E402
from app.data_sources.path_resolver import DEFAULT_DATES, resolve_dim_files, resolve_ods_file  # noqa: E402
from infra.etl.coverage_manifest import loading  # noqa: E402

PILE_TYPES: tuple[str, ...] = (
    "v2g_30", "v2g_60", "v2g_120", "v2g_inf", "ac",
    "dc_30", "dc_60", "dc_120", "dc_250", "dc_480", "dc_1k", "dc_inf",
)
PILE_GROUPS: dict[str, tuple[str, ...]] = {
    "ac": ("ac",),
    "dc": ("dc_30", "dc_60", "dc_120", "dc_250", "dc_480", "dc_1k"),
    "v2g": ("v2g_30", "v2g_60", "v2g_120"),
    "unlimited": ("dc_inf", "v2g_inf"),
}
GROUP_ORDER: tuple[str, ...] = ("ac", "dc", "v2g", "unlimited")
FAULT_DATE = "2026-09-07"
FAULT_SLOTS = 12


def _opt(v: Any) -> Any:
    """Convert NaN/NA/numpy scalars to Python None/float for MySQL parameters."""
    if v is None:
        return None
    try:
        if pd.isna(v):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(v, (np.integer,)):
        return int(v)
    if isinstance(v, (np.floating,)):
        return float(v)
    if isinstance(v, (pd.Timestamp,)):
        return v.to_pydatetime()
    return v


def _rows(df: pd.DataFrame) -> list[tuple[Any, ...]]:
    out: list[tuple[Any, ...]] = []
    for rec in df.itertuples(index=False, name=None):
        out.append(tuple(_opt(x) for x in rec))
    return out


def _delete_date(repo: MySQLRepository, table: str, date_iso: str) -> None:
    repo.execute(f"DELETE FROM {table} WHERE date = %s", (date_iso,))


def _replace_date_table(repo: MySQLRepository, table: str, date_iso: str, sql: str, rows: list[tuple[Any, ...]]) -> None:
    _delete_date(repo, table, date_iso)
    repo.execute_many(sql, rows, chunk_size=4000)


# --------------------------------------------------------------------------- DIM
def load_dims(repo: MySQLRepository) -> dict[str, Any]:
    dim_files = resolve_dim_files(REPO_ROOT / "01-数据")
    t0 = time.time()

    grid = pd.read_csv(dim_files["sh_grid_500m"], dtype={"grid_id": str})
    grid = grid.rename(columns={
        "xzq_name": "district", "jd_name": "street",
        "centroid_x": "lng", "centroid_y": "lat",
    })
    grid = grid[["grid_id", "district", "street", "lng", "lat", "big_grid_id"]].drop_duplicates("grid_id")
    repo.execute("DELETE FROM dim_grid")
    repo.execute_many(
        "INSERT INTO dim_grid (grid_id,district,street,lng,lat,big_grid_id) VALUES (%s,%s,%s,%s,%s,%s)",
        _rows(grid), chunk_size=5000,
    )

    pile = pd.read_csv(dim_files["pile_info"], dtype={"pile_id": str, "station_id": str, "grid_id": str, "pile_type": str})
    pile["build_year"] = pile["build_year"].astype("Int64")
    pile_out = pile[["pile_id", "station_id", "grid_id", "pile_type", "rated_power_kw", "status", "operator", "build_year"]]
    repo.execute("DELETE FROM dim_pile_info")
    repo.execute_many(
        "INSERT INTO dim_pile_info (pile_id,station_id,grid_id,pile_type,rated_power_kw,status,operator,build_year) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
        _rows(pile_out), chunk_size=5000,
    )

    station = pd.read_csv(dim_files["station_info"], dtype={"station_id": str, "grid_id": str})
    station_out = station[["station_id", "grid_id", "operator", "v2g_capable", "pile_cnt", "total_power_kw"]].rename(
        columns={"pile_cnt": "pile_count"}
    )
    repo.execute("DELETE FROM dim_station_info")
    repo.execute_many(
        "INSERT INTO dim_station_info (station_id,grid_id,operator,v2g_capable,pile_count,total_power_kw) "
        "VALUES (%s,%s,%s,%s,%s,%s)",
        _rows(station_out), chunk_size=5000,
    )

    profile = pd.read_csv(dim_files["grid_pile_profile"], dtype={"grid_id": str, "pile_type": str}).rename(
        columns={"pile_cnt": "pile_count"}
    )
    profile = profile[["grid_id", "pile_type", "pile_count", "swap_station"]]
    repo.execute("DELETE FROM dim_grid_pile_profile")
    repo.execute_many(
        "INSERT INTO dim_grid_pile_profile (grid_id,pile_type,pile_count,swap_station) VALUES (%s,%s,%s,%s)",
        _rows(profile), chunk_size=5000,
    )

    piled = profile.groupby("grid_id", as_index=False)["pile_count"].sum()
    piled_set = set(piled.loc[piled["pile_count"] > 0, "grid_id"].astype(str))
    print(
        f"[dims] grid={len(grid)} pile={len(pile)} station={len(station)} profile={len(profile)} "
        f"piled_grids={len(piled_set)} elapsed={time.time()-t0:.1f}s",
        flush=True,
    )
    return {"grid": grid, "pile": pile, "station": station, "profile": profile, "piled_grids": piled_set}


# --------------------------------------------------------------------------- per date
def compute_date(repo: MySQLRepository, dims: dict[str, Any], dt: str) -> dict[str, Any]:
    date_iso = f"{dt[:4]}-{dt[4:6]}-{dt[6:8]}"
    data_dir = REPO_ROOT / "01-数据"
    grid_df: pd.DataFrame = dims["grid"]
    pile_dim: pd.DataFrame = dims["pile"]
    piled_set: set[str] = dims["piled_grids"]
    piled_sorted = sorted(piled_set)

    t0 = time.time()
    # ---------------------------------------------------------------- power
    power_path = resolve_ods_file(data_dir, "power", dt)
    power = pd.read_csv(
        power_path,
        usecols=["grid_id", "slot", "charge_load", "pv_gen", "station_load"],
        dtype={"grid_id": str, "slot": "int16"},
    )
    power["grid_id"] = power["grid_id"].astype(str)
    power = power.drop_duplicates(["grid_id", "slot"], keep="first")
    neg_power_rows = int(
        ((power["charge_load"] < 0) | (power["station_load"] < 0) | (power["pv_gen"] < 0)).sum()
    )
    power_dirty = (
        (power["charge_load"] < 0) | (power["station_load"] < 0) | (power["pv_gen"] < 0)
    )
    power["dirty_power"] = power_dirty.astype("int8")

    slot_city = power.groupby("slot", as_index=False)["charge_load"].sum()
    energy_kwh = float(slot_city["charge_load"].sum() * 0.25)
    peak_row = slot_city.loc[slot_city["charge_load"].idxmax()]
    peak_load_kw = float(peak_row["charge_load"])
    peak_slot = int(peak_row["slot"])
    avg_charge_load_kw = energy_kwh / 24.0

    power_piled = power[power["grid_id"].isin(piled_set)][
        ["grid_id", "slot", "charge_load", "pv_gen", "station_load", "dirty_power"]
    ].rename(columns={"charge_load": "charge_load_kw", "pv_gen": "pv_gen_kw", "station_load": "station_load_kw"})

    # outage missing rates (2026-09-07 slots 69-80 only)
    outage_stats: dict[str, Any] = {}
    if date_iso == FAULT_DATE:
        win = power[power["slot"].between(69, 80)]
        win_piled = win[win["grid_id"].isin(piled_set)]
        piled_missing = 5000 * FAULT_SLOTS - len(win_piled)
        all_missing = 28110 * FAULT_SLOTS - len(win)
        outage_stats = {
            "all": (piled_missing, 28110 * FAULT_SLOTS, piled_missing / (28110 * FAULT_SLOTS)),
            "piled": (piled_missing, 5000 * FAULT_SLOTS, piled_missing / (5000 * FAULT_SLOTS)),
            "all_observed": (all_missing, 28110 * FAULT_SLOTS, all_missing / (28110 * FAULT_SLOTS)),
        }
    print(
        f"[{dt}] power rows={len(power)} energy={energy_kwh:.2f} peak={peak_load_kw:.1f}@{peak_slot} "
        f"neg={neg_power_rows} elapsed={time.time()-t0:.1f}s",
        flush=True,
    )

    # ---------------------------------------------------------------- pile (wide -> long aggregations)
    pile_path = resolve_ods_file(data_dir, "pile", dt)
    pile_cols = ["grid_id", "slot"] + [f"{pt}_{suf}" for pt in PILE_TYPES for suf in ("t", "o", "f", "p")]
    pile = pd.read_csv(pile_path, usecols=pile_cols, dtype={"grid_id": str, "slot": "int16"})
    pile["grid_id"] = pile["grid_id"].astype(str)
    pile = pile.drop_duplicates(["grid_id", "slot"], keep="first")
    occ_cols = [f"{pt}_o" for pt in PILE_TYPES]
    p_cols = [f"{pt}_p" for pt in PILE_TYPES]
    pile["pile_occupied"] = pile[occ_cols].fillna(0.0).sum(axis=1)
    pile["pile_power_sum"] = pile[p_cols].fillna(0.0).sum(axis=1)
    neg_pile_mask = (pile[p_cols].fillna(0.0) < 0).any(axis=1)
    balance_mask = pd.Series(False, index=pile.index)
    for pt in PILE_TYPES:
        t = pile[f"{pt}_t"].fillna(0.0)
        o = pile[f"{pt}_o"].fillna(0.0)
        f = pile[f"{pt}_f"].fillna(0.0)
        balance_mask = balance_mask | ((t - (o + f)).abs() > 1e-6)
    negative_pile_rows = int(neg_pile_mask.sum())
    pile_balance_error_rows = int(balance_mask.sum())
    pile["dirty_pile"] = (neg_pile_mask | balance_mask).astype("int8")
    pile_piled = pile[pile["grid_id"].isin(piled_set)][
        ["grid_id", "slot", "pile_occupied", "pile_power_sum", "dirty_pile"]
    ]
    print(
        f"[{dt}] pile rows={len(pile)} neg={negative_pile_rows} balance_err={pile_balance_error_rows} "
        f"elapsed={time.time()-t0:.1f}s",
        flush=True,
    )

    # ---------------------------------------------------------------- vehicle
    veh_path = resolve_ods_file(data_dir, "vehicle", dt)
    veh = pd.read_csv(
        veh_path,
        usecols=["start_time_15min", "grid_id", "vehicle_type", "num_vehicle", "num_vehicle_c"],
        dtype={"start_time_15min": str, "grid_id": str, "vehicle_type": str, "num_vehicle": "float64", "num_vehicle_c": "float64"},
    )
    veh["grid_id"] = veh["grid_id"].astype(str)
    total_veh_rows = len(veh)
    dedup_mask = ~veh.duplicated(["start_time_15min", "grid_id", "vehicle_type"], keep="first")
    vehicle_duplicate_rows = int((~dedup_mask).sum())
    veh = veh.loc[dedup_mask].copy()
    valid_grids = set(grid_df["grid_id"].astype(str))
    invalid_veh_mask = ~veh["grid_id"].isin(valid_grids)
    invalid_vehicle_grid_rows = int(invalid_veh_mask.sum())
    veh = veh.loc[~invalid_veh_mask].copy()
    ts = pd.to_datetime(veh["start_time_15min"], format="%Y-%m-%d %H:%M")
    veh["slot"] = (ts.dt.hour * 4 + ts.dt.minute // 15 + 1).astype("int16")

    # vehicle daily average for ALL grids (needed by ads_grid_gap + full 28,110 heatmap snapshot)
    veh_all = veh.groupby("grid_id", as_index=False).agg(
        veh_sum=("num_vehicle", "sum"),
        veh_chg_sum=("num_vehicle_c", "sum"),
        veh_nslots=("slot", "nunique"),
    )
    veh_all["veh_avg"] = veh_all["veh_sum"] / veh_all["veh_nslots"].clip(lower=1)
    veh_all["veh_chg_avg"] = veh_all["veh_chg_sum"] / veh_all["veh_nslots"].clip(lower=1)
    veh_avg_all = veh_all.set_index("grid_id")["veh_avg"]
    veh_chg_avg_all = veh_all.set_index("grid_id")["veh_chg_avg"]
    del veh_all

    veh_piled = veh[veh["grid_id"].isin(piled_set)]
    veh_agg = veh_piled.groupby(["grid_id", "slot"], as_index=False).agg(
        veh_count=("num_vehicle", "sum"), charging_veh_count=("num_vehicle_c", "sum")
    )
    print(
        f"[{dt}] vehicle raw={total_veh_rows} dup={vehicle_duplicate_rows} invalid_grid={invalid_vehicle_grid_rows} "
        f"after={len(veh)} elapsed={time.time()-t0:.1f}s",
        flush=True,
    )
    del veh, veh_piled

    # ---------------------------------------------------------------- dims derived
    grid_cap = pile_dim.groupby("grid_id")["rated_power_kw"].sum()
    grid_pcnt = pile_dim.groupby("grid_id")["pile_id"].count()
    total_capacity = float(pile_dim["rated_power_kw"].sum())
    normal_pile = pile_dim[pile_dim["status"] == "正常"]
    normal_capacity = float(normal_pile["rated_power_kw"].sum())
    pile_count = int(len(pile_dim))
    normal_pile_count = int(len(normal_pile))

    # ---------------------------------------------------------------- dws_panel skeleton
    skeleton = pd.MultiIndex.from_product([piled_sorted, range(1, 97)], names=["grid_id", "slot"]).to_frame(index=False)
    dws = skeleton.merge(power_piled, on=["grid_id", "slot"], how="left")
    dws = dws.merge(
        pile_piled[["grid_id", "slot", "pile_occupied", "dirty_pile"]],
        on=["grid_id", "slot"], how="left",
    )
    dws["has_pile"] = dws["pile_occupied"].notna()
    dws = dws.merge(veh_agg, on=["grid_id", "slot"], how="left")
    dws["has_vehicle"] = dws["veh_count"].notna()
    dws["capacity_kw"] = dws["grid_id"].map(grid_cap).astype(float)
    dws["missing_power"] = dws["charge_load_kw"].isna().astype("int8")
    dws["missing_vehicle"] = (~dws["has_vehicle"]).astype("int8")
    dws["missing_pile"] = (~dws["has_pile"]).astype("int8")
    dws["dirty"] = (
        dws["dirty_power"].fillna(0).astype("int8")
        | dws["dirty_pile"].fillna(0).astype("int8")
    ).astype("int8")
    dws.insert(0, "date", date_iso)
    dws_out_cols = [
        "date", "slot", "grid_id", "charge_load_kw", "station_load_kw", "pv_gen_kw",
        "veh_count", "charging_veh_count", "pile_occupied", "capacity_kw",
        "missing_power", "missing_vehicle", "missing_pile", "dirty",
    ]
    dws_rows = _rows(dws[dws_out_cols])
    _delete_date(repo, "dws_panel", date_iso)
    repo.execute_many(
        "INSERT INTO dws_panel (date,slot,grid_id,charge_load_kw,station_load_kw,pv_gen_kw,veh_count,"
        "charging_veh_count,pile_occupied,capacity_kw,missing_power,missing_vehicle,missing_pile,dirty) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        dws_rows, chunk_size=4000,
    )
    del dws_rows
    print(f"[{dt}] dws_panel rows={len(dws)} elapsed={time.time()-t0:.1f}s", flush=True)

    # ---------------------------------------------------------------- ads_grid_heatmap (ALL 28,110 grids snapshot)
    dws["_energy"] = dws["charge_load_kw"] * 0.25
    g = dws.groupby("grid_id", as_index=False).agg(
        energy_kwh=("_energy", "sum"),
        sum_charge_load=("charge_load_kw", "sum"),
        valid_slots=("charge_load_kw", "count"),
        avg_veh_count=("veh_count", "mean"),
        avg_charging_veh_count=("charging_veh_count", "mean"),
    )
    g["avg_charge_load_kw"] = g["sum_charge_load"] / 96.0
    g["capacity_kw"] = g["grid_id"].map(grid_cap).astype(float)
    g["pile_count"] = g["grid_id"].map(grid_pcnt).fillna(0).astype(int)
    g["load_ratio"] = np.where(
        (g["capacity_kw"] > 0) & (g["valid_slots"] > 0),
        g["avg_charge_load_kw"] / g["capacity_kw"],
        np.nan,
    )

    # non-piled grids: full snapshot includes all 28,110 grids; charge power is defined 0,
    # load_ratio/车桩比 undefined (capacity 0), vehicle averages still available from vehicle ODS.
    non_piled = grid_df.loc[~grid_df["grid_id"].isin(piled_set), ["grid_id"]].copy()
    power_all_daily = power.groupby("grid_id", as_index=False).agg(
        sum_charge=("charge_load", "sum"), valid_slots=("slot", "count")
    )
    non_piled = non_piled.merge(power_all_daily, on="grid_id", how="left")
    non_piled["energy_kwh"] = non_piled["sum_charge"].fillna(0.0) * 0.25
    non_piled["avg_charge_load_kw"] = non_piled["sum_charge"].fillna(0.0) / 96.0
    non_piled["valid_slots"] = non_piled["valid_slots"].fillna(0).astype(int)
    non_piled["avg_veh_count"] = non_piled["grid_id"].map(veh_avg_all).astype(float)
    non_piled["avg_charging_veh_count"] = non_piled["grid_id"].map(veh_chg_avg_all).astype(float)
    non_piled["capacity_kw"] = 0.0
    non_piled["pile_count"] = 0
    non_piled["load_ratio"] = np.nan
    g = pd.concat(
        [
            g[["grid_id", "energy_kwh", "avg_charge_load_kw", "load_ratio", "avg_veh_count",
               "avg_charging_veh_count", "pile_count", "capacity_kw", "valid_slots"]],
            non_piled[["grid_id", "energy_kwh", "avg_charge_load_kw", "load_ratio", "avg_veh_count",
                       "avg_charging_veh_count", "pile_count", "capacity_kw", "valid_slots"]],
        ],
        ignore_index=True,
    )
    g.insert(0, "date", date_iso)
    heat_cols = [
        "date", "grid_id", "energy_kwh", "avg_charge_load_kw", "load_ratio",
        "avg_veh_count", "avg_charging_veh_count", "pile_count", "capacity_kw", "valid_slots",
    ]
    _replace_date_table(
        repo, "ads_grid_heatmap", date_iso,
        "INSERT INTO ads_grid_heatmap (date,grid_id,energy_kwh,avg_charge_load_kw,load_ratio,"
        "avg_veh_count,avg_charging_veh_count,pile_count,capacity_kw,valid_slots) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        _rows(g[heat_cols]),
    )

    # ---------------------------------------------------------------- ads_kpi
    outage_all = outage_stats.get("all", (None, None, None))
    outage_piled = outage_stats.get("piled", (None, None, None))
    outage_obs = outage_stats.get("all_observed", (None, None, None))
    kpi_row = (
        date_iso, energy_kwh, peak_load_kw, peak_slot,
        (avg_charge_load_kw / total_capacity) if total_capacity > 0 else None,
        avg_charge_load_kw, total_capacity, normal_capacity, pile_count, normal_pile_count,
        len(grid_df), len(piled_set), int(grid_df["district"].nunique()), int(grid_df["street"].nunique()),
        outage_all[2], outage_piled[2], outage_obs[2],
    )
    _delete_date(repo, "ads_kpi", date_iso)
    repo.execute(
        "INSERT INTO ads_kpi (date,energy_kwh,peak_load_kw,peak_slot,load_ratio,avg_charge_load_kw,"
        "capacity_kw,normal_capacity_kw,pile_count,normal_pile_count,grid_count,grid_with_pile_count,"
        "district_count,street_count,outage_missing_rate_all,outage_missing_rate_piled,outage_missing_rate_all_observed) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        kpi_row,
    )

    # ---------------------------------------------------------------- district / street daily
    grid_dist = grid_df.set_index("grid_id")[["district", "street"]]
    power_geo = power[["grid_id", "slot", "charge_load"]].join(grid_dist, on="grid_id")
    # all grids should map; drop unmatched
    power_geo = power_geo.dropna(subset=["district"])
    dist_energy = power_geo.groupby("district", as_index=False)["charge_load"].sum()
    dist_energy["energy_kwh"] = dist_energy["charge_load"] * 0.25
    dist_energy = dist_energy[["district", "energy_kwh"]]

    pile_geo = pile_dim[["grid_id", "rated_power_kw"]].join(grid_dist, on="grid_id").dropna(subset=["district"])
    dist_cap = pile_geo.groupby("district", as_index=False).agg(
        pile_count=("rated_power_kw", "count"), capacity_kw=("rated_power_kw", "sum")
    )
    dist_tbl = grid_df[["district"]].drop_duplicates().merge(dist_energy, on="district", how="left")
    dist_tbl = dist_tbl.merge(dist_cap, on="district", how="left").fillna({"pile_count": 0, "capacity_kw": 0.0})
    dist_tbl["energy_kwh"] = dist_tbl["energy_kwh"].fillna(0.0)
    dist_tbl["load_ratio"] = np.where(
        dist_tbl["capacity_kw"] > 0, (dist_tbl["energy_kwh"] / 24.0) / dist_tbl["capacity_kw"], np.nan
    )
    dist_tbl["pile_count"] = dist_tbl["pile_count"].astype(int)
    dist_tbl.insert(0, "date", date_iso)
    _replace_date_table(
        repo, "ads_district_supply", date_iso,
        "INSERT INTO ads_district_supply (date,district,energy_kwh,pile_count,capacity_kw,load_ratio) VALUES (%s,%s,%s,%s,%s,%s)",
        _rows(dist_tbl[["date", "district", "energy_kwh", "pile_count", "capacity_kw", "load_ratio"]]),
    )

    street_energy = power_geo.groupby(["district", "street"], as_index=False)["charge_load"].sum()
    street_energy["energy_kwh"] = street_energy["charge_load"] * 0.25
    street_energy = street_energy[["district", "street", "energy_kwh"]]
    street_cap = pile_geo.groupby(["district", "street"], as_index=False).agg(
        pile_count=("rated_power_kw", "count"), capacity_kw=("rated_power_kw", "sum")
    )
    street_tbl = grid_df[["district", "street"]].drop_duplicates().merge(street_energy, on=["district", "street"], how="left")
    street_tbl = street_tbl.merge(street_cap, on=["district", "street"], how="left").fillna({"pile_count": 0, "capacity_kw": 0.0})
    street_tbl["energy_kwh"] = street_tbl["energy_kwh"].fillna(0.0)
    street_tbl["load_ratio"] = np.where(
        street_tbl["capacity_kw"] > 0, (street_tbl["energy_kwh"] / 24.0) / street_tbl["capacity_kw"], np.nan
    )
    street_tbl["pile_count"] = street_tbl["pile_count"].astype(int)
    street_tbl.insert(0, "date", date_iso)
    _replace_date_table(
        repo, "ads_street_daily", date_iso,
        "INSERT INTO ads_street_daily (date,district,street,energy_kwh,pile_count,capacity_kw,load_ratio) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s)",
        _rows(street_tbl[["date", "district", "street", "energy_kwh", "pile_count", "capacity_kw", "load_ratio"]]),
    )

    # ---------------------------------------------------------------- ads_grid_gap
    heat_small = g.set_index("grid_id")[["load_ratio", "avg_veh_count"]]
    all_grids = grid_df[["grid_id"]].copy()
    all_grids["pile_cnt"] = all_grids["grid_id"].map(grid_pcnt).fillna(0).astype(int)
    all_grids["veh_avg"] = all_grids["grid_id"].map(veh_avg_all).astype(float)
    all_grids["load_ratio"] = all_grids["grid_id"].map(heat_small["load_ratio"]).astype(float)
    veh_valid = all_grids["veh_avg"].dropna()
    p99_veh = float(veh_valid.quantile(0.99)) if len(veh_valid) else 0.0
    piled_cnt = all_grids.loc[all_grids["pile_cnt"] > 0, "pile_cnt"]
    median_pile = float(piled_cnt.median()) if len(piled_cnt) else 0.0
    lr_valid = all_grids.loc[(all_grids["pile_cnt"] > 0) & all_grids["load_ratio"].notna(), "load_ratio"]
    p99_lr = float(lr_valid.quantile(0.99)) if len(lr_valid) else 0.0

    demand_raw = np.where(p99_veh > 0, all_grids["veh_avg"].fillna(0.0) / p99_veh * 100.0, 0.0)
    supply_raw = np.where(
        (median_pile > 0) & (all_grids["pile_cnt"] > 0), all_grids["pile_cnt"] / median_pile * 100.0, 0.0
    )
    pressure_raw = np.where(
        (p99_lr > 0) & (all_grids["pile_cnt"] > 0) & all_grids["load_ratio"].notna(),
        all_grids["load_ratio"].fillna(0.0) / p99_lr * 100.0, 0.0,
    )
    all_grids["demand_score"] = np.clip(demand_raw, 0.0, 100.0)
    all_grids["supply_score"] = np.clip(supply_raw, 0.0, 100.0)
    all_grids["pressure_score"] = np.clip(pressure_raw, 0.0, 100.0)
    all_grids["gap_score"] = (
        0.45 * all_grids["demand_score"]
        + 0.25 * (100.0 - all_grids["supply_score"])
        + 0.30 * all_grids["pressure_score"]
    )
    idle_valid = (all_grids["pile_cnt"] > 0) & (all_grids["load_ratio"].notna())
    all_grids["idle_score"] = np.where(idle_valid, 100.0 - all_grids["pressure_score"], np.nan)
    all_grids.insert(0, "date", date_iso)
    _replace_date_table(
        repo, "ads_grid_gap", date_iso,
        "INSERT INTO ads_grid_gap (date,grid_id,gap_score,idle_score,demand_score,supply_score,pressure_score) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s)",
        _rows(all_grids[["date", "grid_id", "gap_score", "idle_score", "demand_score", "supply_score", "pressure_score"]]),
        )

    # ---------------------------------------------------------------- ads_pile_structure
    total_pile_n = int(len(pile_dim))
    total_cap_v = float(pile_dim["rated_power_kw"].sum())
    ps_rows: list[tuple[Any, ...]] = []
    for gk in GROUP_ORDER:
        sub = pile_dim[pile_dim["pile_type"].isin(PILE_GROUPS[gk])]
        cnt = int(len(sub))
        cap = float(sub["rated_power_kw"].sum())
        ps_rows.append((
            date_iso, gk, cnt, cap,
            (cnt / total_pile_n) if total_pile_n else 0.0,
            (cap / total_cap_v) if total_cap_v else 0.0,
        ))
    _replace_date_table(
        repo, "ads_pile_structure", date_iso,
        "INSERT INTO ads_pile_structure (date,group_key,pile_count,capacity_kw,count_share,capacity_share) "
        "VALUES (%s,%s,%s,%s,%s,%s)",
        ps_rows,
    )

    # ---------------------------------------------------------------- ads_quality
    # reconciliation: pile sum(_p) vs power charge_load on common (grid, slot)
    recon = pile[["grid_id", "slot", "pile_power_sum"]].merge(
        power[["grid_id", "slot", "charge_load"]], on=["grid_id", "slot"], how="inner"
    )
    aligned_count = int(len(recon))
    diff = (recon["pile_power_sum"] - recon["charge_load"]).abs()
    median_diff_kw = float(diff.median()) if aligned_count else None
    over_1kw_count = int((diff > 1.0).sum())

    q_rows: list[tuple[Any, ...]] = []

    def add_q(key: str, num: Any, den: Any, val: Any, unit: str, source: str, note: str) -> None:
        q_rows.append((date_iso, key, _opt(num), _opt(den), _opt(val), unit, source, note))

    add_q("capacity_kw", None, None, total_capacity, "kW", "dim_pile_info", "rated_power_kw 全量求和")
    add_q("normal_capacity_kw", None, None, normal_capacity, "kW", "dim_pile_info", "status=正常 的额定功率求和")
    add_q(
        "capacity_diff_ratio", total_capacity - normal_capacity, total_capacity,
        (total_capacity - normal_capacity) / total_capacity if total_capacity else None,
        "ratio", "dim_pile_info", "（全量容量 - 正常容量）÷ 全量容量",
    )
    add_q("outage_slot_start", None, None, 69 if date_iso == FAULT_DATE else None, "slot", "01-数据/ods/power", "2026-09-07 故障窗口起始 slot")
    add_q("outage_slot_end", None, None, 80 if date_iso == FAULT_DATE else None, "slot", "01-数据/ods/power", "2026-09-07 故障窗口结束 slot")
    if outage_stats:
        add_q("outage_missing_rate_all", outage_stats["all"][0], outage_stats["all"][1], outage_stats["all"][2],
              "ratio", "01-数据/ods/power", "有桩缺测格数 ÷ (28,110 × 12)，任务书全量口径")
        add_q("outage_missing_rate_piled", outage_stats["piled"][0], outage_stats["piled"][1], outage_stats["piled"][2],
              "ratio", "01-数据/ods/power", "有桩缺测格数 ÷ (5,000 × 12)")
        add_q("outage_missing_rate_all_observed", outage_stats["all_observed"][0], outage_stats["all_observed"][1],
              outage_stats["all_observed"][2], "ratio", "01-数据/ods/power", "全网格实际缺测格数 ÷ (28,110 × 12)")
    else:
        add_q("outage_missing_rate_all", None, None, None, "ratio", "01-数据/ods/power", "非故障日无定义")
        add_q("outage_missing_rate_piled", None, None, None, "ratio", "01-数据/ods/power", "非故障日无定义")
        add_q("outage_missing_rate_all_observed", None, None, None, "ratio", "01-数据/ods/power", "非故障日无定义")
    add_q("negative_pile_rows", None, None, negative_pile_rows, "rows", "01-数据/ods/pile", "任一桩型 _p < 0 的行数（保留并标记 dirty）")
    add_q("negative_power_rows", None, None, neg_power_rows, "rows", "01-数据/ods/power", "charge_load/station_load/pv_gen 任一 < 0 的行数（保留并标记 dirty）")
    add_q("vehicle_duplicate_rows", vehicle_duplicate_rows, total_veh_rows, vehicle_duplicate_rows, "rows", "01-数据/ods/vehicle",
          "按 (时间戳, grid_id, vehicle_type) 重复行数，保留首行")
    add_q("invalid_vehicle_grid_rows", invalid_vehicle_grid_rows, total_veh_rows, invalid_vehicle_grid_rows, "rows", "01-数据/ods/vehicle",
          "grid_id 不在 dim_grid 的全量行数，已过滤")
    add_q("pile_balance_error_rows", pile_balance_error_rows, len(pile), pile_balance_error_rows, "rows", "01-数据/ods/pile",
          "任一桩型 _t != _o + _f 的行数")
    add_q("aligned_count", None, None, aligned_count, "cells", "pile vs power", "桩侧与网侧同 (grid_id, slot) 均存在记录的对账格数")
    add_q("median_diff_kw", None, None, median_diff_kw, "kW", "pile vs power", "|Σ_pile(_p) - charge_load| 中位数")
    add_q("over_1kw_count", None, aligned_count, over_1kw_count, "cells", "pile vs power", "|Σ_pile(_p) - charge_load| > 1 kW 的格数")
    _replace_date_table(
        repo, "ads_quality", date_iso,
        "INSERT INTO ads_quality (date,metric_key,numerator,denominator,metric_value,unit,source_table,note) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
        q_rows,
    )

    summary = {
        "date": date_iso,
        "dws_rows": 5000 * 96,
        "energy_kwh": energy_kwh,
        "peak_load_kw": peak_load_kw,
        "peak_slot": peak_slot,
        "load_ratio": (avg_charge_load_kw / total_capacity) if total_capacity else None,
        "outage": outage_stats,
        "vehicle_duplicate_rows": vehicle_duplicate_rows,
        "negative_power_rows": neg_power_rows,
        "negative_pile_rows": negative_pile_rows,
        "aligned_count": aligned_count,
        "median_diff_kw": median_diff_kw,
        "over_1kw_count": over_1kw_count,
        "p99_veh": p99_veh,
        "median_pile": median_pile,
        "p99_load_ratio": p99_lr,
    }
    print(f"[{dt}] DONE elapsed={time.time()-t0:.1f}s summary={summary}", flush=True)
    return summary


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dates", default="20260907", help="YYYYMMDD, comma-separated, or 'all'")
    ap.add_argument("--skip-dims", action="store_true")
    ap.add_argument("--tables", default="all", help="all or comma list of kpi,quality,heatmap,... (accepted for future use)")
    args = ap.parse_args()

    dates = list(DEFAULT_DATES) if args.dates.lower() == "all" else [d.strip() for d in args.dates.split(",") if d.strip()]
    settings = get_settings()
    t_all = time.time()
    with loading("mysql"), closing(MySQLRepository(settings=settings, readonly=False)) as repo:
        dims = load_dims(repo)
        summaries = [compute_date(repo, dims, dt) for dt in dates]
    print(f"ALL DONE dates={dates} elapsed={time.time()-t_all:.1f}s count={len(summaries)}", flush=True)


if __name__ == "__main__":
    main()
