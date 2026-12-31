"""Read host-verified historical coverage. No I/O to serving databases here."""
from __future__ import annotations

import json
import os
from datetime import date as Date
from pathlib import Path

from app.config import REPO_ROOT, get_settings
from app.data_sources.path_resolver import DEFAULT_DATES

DIRECTORY = REPO_ROOT / "tmp" / "data_coverage"
DAYS = tuple(Date.fromisoformat(day).isoformat() for day in DEFAULT_DATES)


def endpoints():
    s = get_settings()
    return {
        "mysql": f"{s.mysql_host}:{s.mysql_port}/{s.mysql_database}",
        "hive": f"{s.hive_host}:{s.hive_port}/cpw_app",
        "hbase": f"{s.hbase_thrift_host}:{s.hbase_thrift_port}/{s.hbase_namespace}",
    }


def _table(name):
    return name.removeprefix("cpw_app.").removeprefix("hbase.").removeprefix(f"{get_settings().hbase_namespace}:")


def _stamp(stat):
    return stat.st_mtime_ns, stat.st_size, stat.st_ino


class CoverageSnapshot:
    def __init__(self, sources, files):
        self.sources = sources
        self.files = files

    def _current(self, engine):
        try:
            path, stamp = self.files[engine]
            return _stamp(path.stat()) == stamp
        except (KeyError, OSError):
            return False

    def batch(self, engine, table):
        source = self.sources.get(engine, {})
        name = _table(table)
        if source.get("state") == "verified" and source["tables"].get(name) and self._current(engine):
            if source.get("spark_batch") and name.startswith("ads_"):
                return source["spark_batch"]
            return source["batch"]
        return None

    def snapshot_id(self, engine):
        source = self.sources.get(engine, {})
        if source.get("state") == "verified" and self._current(engine):
            value = source.get("snapshot_id")
            return value if isinstance(value, str) and value.strip() else None
        return None

    def status(self, engine, table, *, date=None, date_range=None, grid_id=None):
        source = self.sources.get(engine)
        if not source:
            return "unknown"
        if source["state"] != "verified" or not self._current(engine):
            return "uncovered"
        table = _table(table)
        days = source["tables"].get(table)
        if not isinstance(days, dict):
            return "unknown"
        if date_range:
            if len(date_range) != 2 or any(d not in DAYS for d in date_range):
                return "uncovered"
            wanted = [d for d in DAYS if date_range[0] <= d <= date_range[1]]
        elif date:
            wanted = [date]
        else:
            wanted = DAYS[-1:] if table == "grid_latest" else DAYS
        for day in wanted:
            proof = days.get(day)
            if table in {"grid_15min", "dws_panel"}:
                if not isinstance(proof, frozenset) or not (grid_id in proof if grid_id else len(proof) == 5000):
                    return "uncovered"
            elif proof is not True:
                return "uncovered"
        return "verified" if wanted else "uncovered"


def snapshot(path=None) -> CoverageSnapshot:
    """Missing, unreadable or foreign manifests cannot establish eligibility."""
    sources, files = {}, {}
    for name, endpoint in endpoints().items():
        file = Path(path or DIRECTORY) / f"{name}.json"
        try:
            with file.open(encoding="utf-8") as stream:
                stamp = _stamp(os.fstat(stream.fileno()))
                record = json.load(stream)
        except (OSError, ValueError):
            continue
        if (isinstance(record, dict) and record.get("version") == 1 and record.get("source") == name
                and record.get("endpoint") == endpoint and record.get("state") in ("verified", "loading", "failed")
                and isinstance(record.get("batch"), str) and record["batch"].strip()
                and isinstance(record.get("tables"), dict)
                and (record.get("snapshot_id") is None or (
                    isinstance(record.get("snapshot_id"), str) and record["snapshot_id"].strip()))):
            for key in ("dws_panel", "grid_15min"):
                days = record["tables"].get(key)
                if isinstance(days, dict):
                    for day, ids in days.items():
                        if isinstance(ids, list) and all(isinstance(g, str) and g for g in ids):
                            days[day] = frozenset(ids)
            sources[name] = record
            files[name] = file, stamp
    return CoverageSnapshot(sources, files)
