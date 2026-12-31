"""Optional HBase Thrift point-query repository (Role B).

Tables (namespace cpw, column family `d`):
- cpw:street_15min  rowkey = district|street|date|slot(2 digits)
- cpw:street_daily  rowkey = district|street|date
- cpw:grid_latest   rowkey = grid_id (last day snapshot)
- cpw:grid_15min    rowkey = grid_id|date|slot(2 digits) (optional loader table)

Local stack runs self-built Apache HBase 2.6.6 (infra/hbase, standalone, Thrift 9090).
When HBase is disabled/unreachable callers fall back to MySQL and keep an honest `source`.
"""

from __future__ import annotations

import math
from typing import Any

GRID_QUALITY_FLAGS = {
    "charge_load_kw": "missing_power", "station_load_kw": "missing_power",
    "pv_gen_kw": "missing_power", "energy_kwh": "missing_power", "load_ratio": "missing_power",
    "veh_count": "missing_vehicle", "charging_veh_count": "missing_vehicle",
    "pile_occupied": "missing_pile",
}
STRING_FIELDS = {"district", "street", "date", "grid_id", "xzq_name", "jd_name"}


def normalize_grid_observation(row: dict[str, Any]) -> dict[str, Any]:
    """Legacy grid_15min writes NULL as zero. Only a valid flag can attest a reading."""
    return {
        key: None if key in GRID_QUALITY_FLAGS and row.get(GRID_QUALITY_FLAGS[key]) != 0 else value
        for key, value in row.items()
    }


def _decode_value(field: str, raw: bytes | str) -> Any:
    s = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
    if field in STRING_FIELDS:
        return s
    if not s.strip():
        return None
    try:
        f = float(s)
        if not math.isfinite(f):
            return None
        return int(f) if field in {"slot", "pile_cnt", "pile_count", "valid_slots", "piles",
                                   "grid_count", "missing_count"} and f.is_integer() else f
    except ValueError:
        return None


def _decode_row(row: dict[bytes, bytes]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in row.items():
        key = k.decode("utf-8") if isinstance(k, bytes) else str(k)
        field = key.split(":", 1)[1] if ":" in key else key
        out[field] = _decode_value(field, v)
    return out


class HBaseRepository:
    """Prefix-scan `cpw:street_15min` and single-point `cpw:street_daily` / `cpw:grid_latest`."""

    def __init__(
        self,
        enabled: bool = False,
        host: str = "127.0.0.1",
        port: int = 9090,
        namespace: str = "cpw",
        timeout_ms: int = 15000,
    ) -> None:
        self.enabled = enabled
        self.host = host
        self.port = int(port)
        self.namespace = namespace
        self.timeout_ms = timeout_ms
        self._conn: Any = None

    def _table(self, name: str) -> Any:
        if not self.enabled:
            raise RuntimeError("HBaseRepository is disabled")
        import happybase  # type: ignore

        if self._conn is None:
            self._conn = happybase.Connection(self.host, port=self.port, timeout=self.timeout_ms)
            self._conn.open()
        return self._conn.table(f"{self.namespace}:{name}")

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass
            self._conn = None

    def ping(self) -> bool:
        try:
            import happybase  # type: ignore

            conn = happybase.Connection(self.host, port=self.port, timeout=3000)
            conn.open()
            conn.tables()
            conn.close()
            return True
        except Exception:  # noqa: BLE001
            return False

    def scan_street_15min(self, district: str, street: str, data_date: str,
                          *, slot: int | None = None) -> list[dict[str, Any]]:
        table = self._table("street_15min")
        rows: list[dict[str, Any]] = []
        if slot is not None:
            rowkey = f"{district}|{street}|{data_date}|{int(slot):02d}"
            data = table.row(rowkey.encode("utf-8"))
            items = [(rowkey.encode("utf-8"), data)] if data else []
        else:
            prefix = f"{district}|{street}|{data_date}|"
            items = list(table.scan(row_prefix=prefix.encode("utf-8")))
        for key, data in items:
            item = _decode_row(data)
            if item.get("pile_cnt") == 0:
                # The original loader padded streets outside the panel with 96 synthetic zeros.
                for field in ("charge_load", "station_load", "pv_gen", "num_vehicle", "num_charging", "pile_occupied"):
                    if field in item:
                        item[field] = None
            item["rowkey"] = key.decode("utf-8") if isinstance(key, bytes) else str(key)
            rows.append(item)
        rows.sort(key=lambda r: int(r.get("slot") or 0))
        return rows

    def get_street_daily(self, district: str, street: str, data_date: str) -> list[dict[str, Any]]:
        rowkey = f"{district}|{street}|{data_date}".encode("utf-8")
        data = self._table("street_daily").row(rowkey)
        if not data:
            return []
        item = _decode_row(data)
        item["rowkey"] = rowkey.decode("utf-8")
        return [item]

    def get_grid_latest(self, grid_id: str) -> list[dict[str, Any]]:
        rowkey = str(grid_id).encode("utf-8")
        data = self._table("grid_latest").row(rowkey)
        if not data:
            return []
        item = _decode_row(data)
        if item.get("valid_slots") == 0:
            for field in ("charge_load", "avg_charge_load_kw", "energy_kwh", "load_ratio"):
                if field in item:
                    item[field] = None
        item["grid_id"] = str(grid_id)
        item["rowkey"] = str(grid_id)
        return [item]

    def scan_grid_15min(self, grid_id: str, data_date: str, slot: int | None = None) -> list[dict[str, Any]]:
        """Single point (slot given) or 96-slot curve for one grid and date."""
        table = self._table("grid_15min")
        if slot is not None:
            rowkey = f"{grid_id}|{data_date}|{int(slot):02d}".encode("utf-8")
            data = table.row(rowkey)
            if not data:
                return []
            item = normalize_grid_observation(_decode_row(data))
            item["rowkey"] = rowkey.decode("utf-8")
            return [item]
        prefix = f"{grid_id}|{data_date}|".encode("utf-8")
        rows = []
        for key, data in table.scan(row_prefix=prefix):
            item = normalize_grid_observation(_decode_row(data))
            item["rowkey"] = key.decode("utf-8") if isinstance(key, bytes) else str(key)
            rows.append(item)
        rows.sort(key=lambda r: int(r.get("slot") or 0))
        return rows
