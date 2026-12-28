"""Pure helper utilities shared by deterministic analysis operators.

Zero database, tool, credential, or SQL imports.
"""
from __future__ import annotations

import math
from decimal import Decimal
from typing import Any

# Pure metric metadata (mirrors semantic/metrics.py without coupling to SQL expressions)
METRIC_CATALOG: dict[str, tuple[str, str, bool]] = {
    # key: (label, unit, additive)
    "charge_load_kw": ("充电负荷", "kW", True),
    "energy_kwh": ("充电量", "kWh", True),
    "veh_count": ("车流量", "辆", True),
    "charging_veh_count": ("充电车辆数", "辆", True),
    "avg_veh_count": ("日均车辆数", "辆", False),
    "avg_charging_veh_count": ("日均充电车辆数", "辆", False),
    "load_ratio": ("负载率", "ratio", False),
    "avg_charge_load_kw": ("日均充电负荷", "kW", False),
    "peak_load_kw": ("峰值负荷", "kW", False),
    "pile_count": ("充电桩数", "根", True),
    "piled_grid_count": ("有桩网格数", "个", False),
    "grid_count": ("网格数", "个", False),
    "capacity_kw": ("额定容量", "kW", True),
    "gap_score": ("供需缺口得分", "score", False),
    "idle_score": ("闲置得分", "score", False),
    "missing_rate": ("缺测率", "ratio", False),
    "station_load_kw": ("台区负荷", "kW", True),
    "pv_gen_kw": ("光伏发电功率", "kW", True),
}

NON_METRIC_FIELDS: frozenset[str] = frozenset({
    "date",
    "data_date",
    "target_date",
    "slot",
    "target_slot",
    "p96",
    "time_label",
    "window_start",
    "window_end",
    "updated_at",
    "issued_at",
    "district",
    "street",
    "grid_id",
    "station_id",
    "pile_id",
    "operator",
    "pile_type",
    "group_key",
    "status",
    "series",
    "label",
    "unit",
    "mode",
    "model_name",
    "batch_id",
    "source_table",
    "metric_key",
    "note",
    "warning",
    "risk",
    "completed",
    "stale",
    "provisional",
    "placeholder",
    "observed_count",
    "grid_count",
    "record_count",
    "missing_count",
    "common_count",
    "missing_power",
    "missing_vehicle",
    "missing_pile",
    "missing",
    "rank",
    "lng",
    "lat",
    "horizon",
})

PREFERRED_METRIC_ORDER: tuple[str, ...] = (
    "charge_load_kw",
    "energy_kwh",
    "veh_count",
    "charging_veh_count",
    "load_ratio",
    "avg_charge_load_kw",
    "peak_load_kw",
    "pile_count",
    "capacity_kw",
    "gap_score",
    "idle_score",
    "avg_veh_count",
    "avg_charging_veh_count",
    "missing_rate",
)


def safe_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        val = float(value)
        return val if math.isfinite(val) else None
    try:
        val = float(value)
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None


def safe_int(value: Any) -> int | None:
    f = safe_float(value)
    if f is None:
        return None
    return int(round(f))


def has_non_finite(obj: Any) -> bool:
    """Return True if any nested float/Decimal is NaN or Inf."""
    if isinstance(obj, bool):
        return False
    if isinstance(obj, (float, Decimal)):
        return not math.isfinite(float(obj))
    if isinstance(obj, dict):
        return any(has_non_finite(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(has_non_finite(v) for v in obj)
    return False


def sanitize_obj(obj: Any) -> Any:
    """Recursively replace non-finite floats/Decimals with None."""
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, Decimal):
        val = float(obj)
        return val if math.isfinite(val) else None
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: sanitize_obj(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [sanitize_obj(v) for v in obj]
    return obj


def slot_to_time_label(slot: int) -> str:
    """Convert 1-based slot (1..96) to HH:MM."""
    clamped = max(1, min(96, int(slot)))
    minutes = (clamped - 1) * 15
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def metric_label(metric: str) -> str:
    meta = METRIC_CATALOG.get(metric)
    return meta[0] if meta else metric


def metric_unit(metric: str, fallback: str = "") -> str:
    meta = METRIC_CATALOG.get(metric)
    if meta:
        return meta[1]
    return fallback


def metric_is_additive(metric: str) -> bool:
    meta = METRIC_CATALOG.get(metric)
    if meta is not None:
        return meta[2]
    if metric.endswith(("_ratio", "_rate", "_pct", "_score")) or metric.startswith("avg_"):
        return False
    return True


def detect_metric_from_rows(
    rows: list[dict[str, Any]],
    *,
    preferred: str | None = None,
) -> str | None:
    """Infer the primary numeric metric column from rows."""
    if preferred:
        if any(preferred in r for r in rows):
            return preferred
        # Special case: energy_kwh derivable from 15-min charge_load_kw
        if preferred == "energy_kwh" and any("charge_load_kw" in r for r in rows):
            return preferred
    if not rows:
        return preferred
    all_keys: list[str] = []
    seen: set[str] = set()
    for row in rows:
        for k in row.keys():
            if k not in seen:
                seen.add(k)
                all_keys.append(k)
    for key in PREFERRED_METRIC_ORDER:
        if key in seen and any(safe_float(r.get(key)) is not None for r in rows):
            return key
    for key in all_keys:
        if key in NON_METRIC_FIELDS:
            continue
        vals = [r.get(key) for r in rows if r.get(key) is not None]
        if vals and all(safe_float(v) is not None for v in vals):
            return key
    return preferred


def scope_label(scope: dict[str, Any] | None) -> str:
    if not scope:
        return "全市"
    parts = [str(scope[k]) for k in ("district", "street", "grid_id") if scope.get(k)]
    return "".join(parts) if parts else "全市"


def check_evidence_basics_for_verify(
    finding: dict[str, Any],
    evidence_map: dict[str, Any],
) -> bool:
    """Common structural verification gates shared by all operators."""
    if not isinstance(finding, dict) or not isinstance(evidence_map, dict) or not evidence_map:
        return False
    if "status" in finding and finding["status"] != "ok":
        return False
    if has_non_finite(finding.get("rows")) or has_non_finite(finding.get("facts")):
        return False
    for ev in evidence_map.values():
        if not isinstance(ev, dict):
            return False
        if "status" in ev and ev["status"] != "ok":
            return False
    if "evidence_ids" in finding and finding["evidence_ids"] is not None:
        expected_ids = {
            str(e["evidence_id"])
            for e in evidence_map.values()
            if isinstance(e, dict) and e.get("evidence_id")
        }
        actual_ids = {str(eid) for eid in finding["evidence_ids"] if eid}
        if expected_ids and actual_ids != expected_ids:
            return False
    return True


def windows_compatible(win_a: dict[str, Any] | None, win_b: dict[str, Any] | None) -> bool:
    """Check whether two window dicts agree on date, slot, and any shared time bounds."""
    if not win_a or not win_b:
        return True
    for key in ("date", "slot", "window_start", "window_end"):
        if key in win_a and key in win_b and win_a[key] is not None and win_b[key] is not None:
            if win_a[key] != win_b[key]:
                return False
    return True
