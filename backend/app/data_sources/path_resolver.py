"""Course raw dataset path resolver (Shared Base).

Handles the verified double-nested directory structure in `01-数据/ods/vehicle/`
where `dt=20260901` and `dt=20260902` are single-layer while `dt=20260903..20260907`
are double-nested (`dt=YYYYMMDD/dt=YYYYMMDD/vehicle_15min.csv`).
"""

from __future__ import annotations

from pathlib import Path
from typing import Sequence

ODS_DOMAINS: tuple[str, ...] = ("vehicle", "pile", "power")

ODS_FILENAMES: dict[str, str] = {
    "vehicle": "vehicle_15min.csv",
    "pile": "charge_15min.csv",
    "power": "power_15min.csv",
}

DIM_FILENAMES: dict[str, str] = {
    "sh_grid_500m": "sh_grid_500m.csv",
    "pile_info": "pile_info.csv",
    "station_info": "station_info.csv",
    "grid_pile_profile": "grid_pile_profile.csv",
}

DEFAULT_DATES: tuple[str, ...] = (
    "20260901",
    "20260902",
    "20260903",
    "20260904",
    "20260905",
    "20260906",
    "20260907",
)


def _normalize_data_root(data_dir: Path | str) -> Path:
    """Accept either `.../01-数据` directly or a parent folder containing `01-数据`."""
    root = Path(data_dir)
    nested = root / "01-数据"
    if (root / "ods").is_dir() or (root / "dim").is_dir():
        return root
    if nested.is_dir():
        return nested
    return root


def resolve_ods_file(data_dir: Path | str, domain: str, dt: str) -> Path:
    """Resolve an ODS CSV file, probing both single-layer and double-nested `dt=` layouts."""
    if domain not in ODS_FILENAMES:
        raise ValueError(
            f"Unsupported ODS domain {domain!r}; expected one of {ODS_DOMAINS}"
        )

    base = _normalize_data_root(data_dir)
    filename = ODS_FILENAMES[domain]
    partition = f"dt={dt}"

    candidates = (
        base / "ods" / domain / partition / filename,
        base / "ods" / domain / partition / partition / filename,
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate

    tried = ", ".join(str(c) for c in candidates)
    raise FileNotFoundError(
        f"ODS file not found for domain={domain!r}, dt={dt!r}. Probed: {tried}"
    )


def list_all_ods_files(
    data_dir: Path | str,
    dates: Sequence[str] = DEFAULT_DATES,
) -> dict[str, dict[str, Path]]:
    """Resolve all ODS files across (`vehicle`, `pile`, `power`) for the requested dates."""
    result: dict[str, dict[str, Path]] = {}
    for domain in ODS_DOMAINS:
        result[domain] = {dt: resolve_ods_file(data_dir, domain, dt) for dt in dates}
    return result


def resolve_dim_files(data_dir: Path | str) -> dict[str, Path]:
    """Resolve all 4 static DIM CSV files under `01-数据/dim/`."""
    base = _normalize_data_root(data_dir)
    resolved: dict[str, Path] = {}
    for key, filename in DIM_FILENAMES.items():
        path = base / "dim" / filename
        if not path.is_file():
            raise FileNotFoundError(f"DIM file not found for {key!r}: {path}")
        resolved[key] = path
    return resolved
