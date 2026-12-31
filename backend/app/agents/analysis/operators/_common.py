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


def matches_number(actual, expected, *, abs_tol=1e-3) -> bool:
    """Compare to a recomputed value, preserving the difference between missing and zero."""
    if expected is None:
        return actual is None
    value = safe_float(actual)
    return value is not None and math.isclose(value, float(expected), abs_tol=abs_tol)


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
    rows, facts = finding.get("rows"), finding.get("facts")
    if not isinstance(rows, list) or not rows or not isinstance(facts, dict):
        return False
    if any(not isinstance(row, dict) for row in rows) or has_non_finite(rows) or has_non_finite(facts):
        return False
    if any(not isinstance(ev, dict) or ev.get("status", "ok") != "ok" for ev in evidence_map.values()):
        return False
    if "evidence_ids" in finding and finding["evidence_ids"] is not None:
        expected_ids = {str(e["evidence_id"]) for e in evidence_map.values() if e.get("evidence_id")}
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
