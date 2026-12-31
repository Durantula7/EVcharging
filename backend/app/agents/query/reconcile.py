"""Deterministic comparison of MySQL and Hive read receipts.

This module contains no I/O and no model calls. It turns paired evidence into
an auditable reconciliation report and never treats one-sided or unverifiable
data as equality.
"""
from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict
from decimal import Decimal
from typing import Any

# Business keys, in decreasing preference. Only columns present on both sides
# can become a row key; probe/measure columns are never used as keys.
_KEY_COLUMNS = (
    "date", "slot", "grid_id", "district", "street", "group_key", "metric_key",
    "metric", "model_name", "evaluation_scope", "pile_type", "build_year", "operator",
    "station_id", "pile_id", "status", "window_start", "target_date", "target_slot",
)
_MAX_DIFFS = 20
DEFAULT_ABS_TOL = 1e-6
DEFAULT_REL_TOL = 1e-9
_COMPARABLE = frozenset({"equal", "equal_with_rounding", "different"})
_STATUS_ORDER = ("incomplete", "observed_only", "different", "equal_with_rounding", "equal")


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float, Decimal)) and not isinstance(value, bool)


def _finite_number(value: Any) -> float | None:
    if not _is_number(value):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _json_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value) if value.is_finite() else str(value)
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _field_equal(left: Any, right: Any, *, abs_tol: float, rel_tol: float) -> tuple[str, float, float]:
    """Return (kind, abs_diff, rel_diff) for one field."""
    if left is None and right is None:
        return "equal", 0.0, 0.0
    if left is None or right is None:
        return "null", 0.0, 0.0
    if _is_number(left) and _is_number(right):
        if left == right:
            return "equal", 0.0, 0.0
        lf, rf = _finite_number(left), _finite_number(right)
        if lf is None or rf is None:
            return "value", float("inf"), float("inf")
        diff = abs(lf - rf)
        scale = max(abs(lf), abs(rf), 1.0)
        if math.isclose(lf, rf, rel_tol=rel_tol, abs_tol=abs_tol):
            return "rounding", diff, diff / scale
        return "value", diff, diff / scale
    if type(left) is not type(right):
        return "type", 0.0, 0.0
    return ("equal", 0.0, 0.0) if left == right else ("value", 0.0, 0.0)


def _row_key(row: dict[str, Any], key_fields: tuple[str, ...]) -> tuple[Any, ...]:
    return tuple(_json_value(row.get(field)) for field in key_fields)


def _key_dict(key: tuple[Any, ...], key_fields: tuple[str, ...]) -> dict[str, Any]:
    return {field: value for field, value in zip(key_fields, key)}


def _choose_key_fields(left_rows: list[dict], right_rows: list[dict]) -> tuple[str, ...]:
    if not left_rows or not right_rows:
        return ()
    if len(left_rows) == 1 and len(right_rows) == 1:
        return ()
    common = [
        field for field in _KEY_COLUMNS
        if all(isinstance(row, dict) and field in row for row in left_rows)
        and all(isinstance(row, dict) and field in row for row in right_rows)
    ]
    for count in range(1, len(common) + 1):
        candidate = tuple(common[:count])
        left_keys = [_row_key(row, candidate) for row in left_rows]
        right_keys = [_row_key(row, candidate) for row in right_rows]
        if len(set(left_keys)) == len(left_keys) and len(set(right_keys)) == len(right_keys):
            return candidate
    return ()


def _canonical_row(row: dict[str, Any]) -> str:
    return json.dumps({str(k): _json_value(v) for k, v in sorted(row.items())},
                      ensure_ascii=False, sort_keys=True, default=str)


def _field_keys(left_rows: list[dict], right_rows: list[dict]) -> list[str]:
    keys: list[str] = []
    for row in (*left_rows, *right_rows):
        if isinstance(row, dict):
            for key in row:
                if key not in keys:
                    keys.append(key)
    return keys


def compare_rows(
    left_rows: list[dict[str, Any]],
    right_rows: list[dict[str, Any]],
    *,
    abs_tol: float = DEFAULT_ABS_TOL,
    rel_tol: float = DEFAULT_REL_TOL,
) -> dict[str, Any]:
    """Compare two row sets by business key, retaining raw values and diffs."""
    left_rows = [row for row in (left_rows or []) if isinstance(row, dict)]
    right_rows = [row for row in (right_rows or []) if isinstance(row, dict)]
    key_fields = _choose_key_fields(left_rows, right_rows)
    differences: list[dict[str, Any]] = []
    max_abs = 0.0
    max_rel = 0.0
    mismatched = 0
    precision_diffs = 0

    def add_diff(key: tuple[Any, ...], field: str, left: Any, right: Any, kind: str, abs_diff=0.0, rel_diff=0.0):
        if len(differences) >= _MAX_DIFFS:
            return
        differences.append(dict(
            key=_key_dict(key, key_fields) if key_fields else {},
            field=field,
            left=_json_value(left),
            right=_json_value(right),
            kind=kind,
            abs_diff=abs_diff,
            rel_diff=rel_diff,
        ))

    def compare_row(key: tuple[Any, ...], left: dict, right: dict):
        nonlocal max_abs, max_rel, mismatched, precision_diffs
        fields = _field_keys([left], [right])
        row_changed = False
        for field in fields:
            if field not in left:
                add_diff(key, field, None, right.get(field), "missing_left")
                row_changed = True
                continue
            if field not in right:
                add_diff(key, field, left.get(field), None, "missing_right")
                row_changed = True
                continue
            kind, abs_diff, rel_diff = _field_equal(left.get(field), right.get(field), abs_tol=abs_tol, rel_tol=rel_tol)
            if kind == "equal":
                continue
            max_abs = max(max_abs, abs_diff if math.isfinite(abs_diff) else max_abs)
            max_rel = max(max_rel, rel_diff if math.isfinite(rel_diff) else max_rel)
            if kind == "rounding":
                precision_diffs += 1
                add_diff(key, field, left.get(field), right.get(field), kind, abs_diff, rel_diff)
            else:
                row_changed = True
                add_diff(key, field, left.get(field), right.get(field), kind, abs_diff, rel_diff)
        if row_changed:
            mismatched += 1

    if not key_fields:
        if len(left_rows) == 1 and len(right_rows) == 1:
            compare_row((), left_rows[0], right_rows[0])
            matched = 1 if not any(d["kind"] not in {"rounding"} for d in differences) else 0
            return dict(
                status="different" if mismatched else ("equal_with_rounding" if precision_diffs else "equal"),
                key_fields=[], rows_left=len(left_rows), rows_right=len(right_rows), matched_keys=matched,
                missing_in_right=0, extra_in_right=0, mismatched_rows=mismatched,
                precision_differences=precision_diffs, max_abs_diff=max_abs, max_rel_diff=max_rel,
                differences=differences,
            )
        # No stable key: compare row multisets without inventing identities.
        left_counter, right_counter = Counter(map(_canonical_row, left_rows)), Counter(map(_canonical_row, right_rows))
        missing = sum((left_counter - right_counter).values())
        extra = sum((right_counter - left_counter).values())
        status = "equal" if not missing and not extra and len(left_rows) == len(right_rows) else "different"
        if status == "different" and not differences and (missing or extra):
            differences.append(dict(key={}, field="__row__", left=missing, right=extra,
                                    kind="multiset", abs_diff=0.0, rel_diff=0.0))
        return dict(
            status=status, key_fields=[], rows_left=len(left_rows), rows_right=len(right_rows),
            matched_keys=sum((left_counter & right_counter).values()), missing_in_right=missing,
            extra_in_right=extra, mismatched_rows=missing + extra, precision_differences=0,
            max_abs_diff=max_abs, max_rel_diff=max_rel, differences=differences,
        )

    left_map: dict[tuple[Any, ...], dict] = {}
    right_map: dict[tuple[Any, ...], dict] = {}
    left_dupes: Counter = Counter()
    right_dupes: Counter = Counter()
    for row in left_rows:
        key = _row_key(row, key_fields)
        left_dupes[key] += 1
        left_map.setdefault(key, row)
    for row in right_rows:
        key = _row_key(row, key_fields)
        right_dupes[key] += 1
        right_map.setdefault(key, row)
    missing_keys = [k for k in left_map if k not in right_map]
    extra_keys = [k for k in right_map if k not in left_map]
    duplicate_keys = [k for k in set(left_dupes) | set(right_dupes) if left_dupes[k] > 1 or right_dupes[k] > 1]
    if duplicate_keys:
        for key in duplicate_keys:
            add_diff(key, "__key__", left_dupes[key], right_dupes[key], "duplicate_key")
        # Preserve counts but fall back to canonical multisets for equality.
        left_counter, right_counter = Counter(map(_canonical_row, left_rows)), Counter(map(_canonical_row, right_rows))
        return dict(
            status="different", key_fields=list(key_fields), rows_left=len(left_rows), rows_right=len(right_rows),
            matched_keys=sum((left_counter & right_counter).values()), missing_in_right=sum((left_counter - right_counter).values()),
            extra_in_right=sum((right_counter - left_counter).values()), mismatched_rows=len(duplicate_keys),
            precision_differences=0, max_abs_diff=0.0, max_rel_diff=0.0, differences=differences,
        )
    for key in left_map:
        if key not in right_map:
            add_diff(key, "__row__", left_map[key], None, "missing_in_right")
        else:
            compare_row(key, left_map[key], right_map[key])
    for key in right_map:
        if key not in left_map:
            add_diff(key, "__row__", None, right_map[key], "extra_in_right")
    status = "different" if mismatched or missing_keys or extra_keys else (
        "equal_with_rounding" if precision_diffs else "equal")
    return dict(
        status=status, key_fields=list(key_fields), rows_left=len(left_rows), rows_right=len(right_rows),
        matched_keys=len(left_map.keys() & right_map.keys()), missing_in_right=len(missing_keys),
        extra_in_right=len(extra_keys), mismatched_rows=mismatched + len(missing_keys) + len(extra_keys),
        precision_differences=precision_diffs, max_abs_diff=max_abs, max_rel_diff=max_rel,
        differences=differences,
    )


def _call(optional, name, *args, **kwargs):
    fn = getattr(optional, name, None)
    if not callable(fn):
        return None
    try:
        return fn(*args, **kwargs)
    except Exception:
        return None


def _read_id(evidence: dict[str, Any]):
    trace = evidence.get("trace") or {}
    return trace.get("read_id") if isinstance(trace, dict) else None


def _group_evidence(evidence: list[dict[str, Any]]):
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in evidence or []:
        if not isinstance(item, dict):
            continue
        group = item.get("pair_id")
        if not group:
            task_id = str(item.get("task_id") or "")
            group = re.sub(r"-(mysql|hive)$", "", task_id)
        groups[group].append(item)
    result = []
    for items in groups.values():
        result.append(sorted(items, key=lambda item: 0 if item.get("engine") == "mysql" else 1))
    return result


def _item_base(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": item.get("id") or item.get("pair_id")
        or re.sub(r"-(mysql|hive)$", "", str(item.get("task_id") or "")) or None,
        "kind": item.get("kind"),
        "label": item.get("label"),
        "message": item.get("message", ""),
        "status": item.get("status", "incomplete"),
        "comparable": item.get("status") in _COMPARABLE,
        "engines": item.get("engines", {}),
        "reads": item.get("reads", []),
        "tables": item.get("tables", []),
        "proof": item.get("proof"),
        "summary": item.get("summary", {}),
        "differences": item.get("differences", []),
        "message_code": item.get("message_code"),
    }


def _is_custom_sql(evidence: dict[str, Any]) -> bool:
    semantic = evidence.get("semantic") or {}
    return (evidence.get("strategy") == "model_sql"
            and semantic.get("pair_kind") == "custom_sql")


def _pair_kind(left: dict[str, Any], right: dict[str, Any]) -> str:
    for evidence in (left, right):
        semantic = evidence.get("semantic") or {}
        if semantic.get("pair_kind"):
            return str(semantic["pair_kind"])
    if _is_custom_sql(left) and _is_custom_sql(right):
        return "custom_sql"
    return "standard"


def _compare_pair(group: list[dict[str, Any]], coverage: Any, *, abs_tol: float, rel_tol: float) -> dict[str, Any]:
    pair_id = group[0].get("pair_id") or re.sub(r"-(mysql|hive)$", "", str(group[0].get("task_id") or "")) or None
    by_engine = {item.get("engine"): item for item in group}
    reads = [{"engine": item.get("engine"), "read_id": _read_id(item), "status": item.get("status"),
              "actual_source": item.get("actual_source"), "error": item.get("error")} for item in group]
    base = {"id": pair_id, "engines": {"left": "mysql", "right": "hive"}, "reads": reads, "tables": [],
            "kind": None, "label": None}
    if len(group) != 2 or set(by_engine) != {"mysql", "hive"}:
        return {**base, "status": "incomplete", "comparable": False,
                "message": "未取得两库独立执行的结果，无法完成对账。",
                "message_code": "missing_pair", "summary": {}, "differences": []}
    left, right = by_engine["mysql"], by_engine["hive"]
    kind = _pair_kind(left, right)
    base["kind"] = kind
    base["tables"] = sorted(set((left.get("semantic") or {}).get("tables") or []) |
                           set((right.get("semantic") or {}).get("tables") or []))
    for evidence in (left, right):
        custom = _is_custom_sql(evidence)
        detail = str(evidence.get("error") or "").strip()
        if (evidence.get("status") not in ("ok", "empty")
                or (not evidence.get("certified") and not custom)
                or evidence.get("truncated") or (evidence.get("coverage") or {}).get("truncated")
                or evidence.get("mode") not in ("real", "replay")
                or evidence.get("expected_source") != evidence.get("engine")):
            engine = evidence.get("engine") or "未知来源"
            message = "两库未同时取得完整的真实查询结果，无法判定是否一致。"
            if detail:
                message = f"{engine} 读取未完成，无法判定是否一致：{detail[:180]}"
            return {**base, "status": "incomplete", "comparable": False,
                    "message": message,
                    "message_code": "incomplete_read", "summary": {}, "differences": []}
    left_id, right_id = _read_id(left), _read_id(right)
    if not left_id or not right_id or left_id == right_id:
        return {**base, "status": "incomplete", "comparable": False,
                "message": "缺少两次独立的读取记录，无法判定是否一致。",
                "message_code": "missing_independent_reads", "summary": {}, "differences": []}
    left_tables = set((left.get("semantic") or {}).get("tables") or [])
    right_tables = set((right.get("semantic") or {}).get("tables") or [])
    if (not left_tables or left_tables != right_tables
            or any(left.get(k) != right.get(k) for k in ("scope", "window", "unit", "metric"))):
        return {**base, "status": "incomplete", "comparable": False,
                "message": "两库口径未对齐，无法判定是否一致。",
                "message_code": "semantic_mismatch", "summary": {}, "differences": []}
    tolerance = ((left.get("semantic") or {}).get("reconcile_tolerance")
                 or (right.get("semantic") or {}).get("reconcile_tolerance") or {})
    if isinstance(tolerance, dict):
        try:
            abs_tol = max(abs_tol, float(tolerance.get("abs_tol", abs_tol)))
            rel_tol = max(rel_tol, float(tolerance.get("rel_tol", rel_tol)))
        except (TypeError, ValueError):
            pass
    tables = sorted(left_tables)
    for evidence in (left, right):
        window = {k: (evidence.get("window") or {}).get(k) for k in ("date", "date_range")}
        window["grid_id"] = (evidence.get("scope") or {}).get("grid_id")
        for table in tables:
            if _call(coverage, "status", evidence.get("engine"), table, **window) != "verified":
                return {**base, "status": "observed_only", "comparable": False,
                        "message": "仅列两库观察值，缺少已验证的同批次覆盖证明。",
                        "message_code": "coverage_unverified", "summary": {}, "differences": []}
    batch_info = {}
    all_batches_equal = True
    for table in tables:
        lb = _call(coverage, "batch", "mysql", table)
        rb = _call(coverage, "batch", "hive", table)
        batch_info[table] = {"mysql": lb, "hive": rb}
        if not lb or rb != lb:
            all_batches_equal = False
    snap_m = _call(coverage, "snapshot_id", "mysql")
    snap_h = _call(coverage, "snapshot_id", "hive")
    proof = None
    if all_batches_equal:
        proof = {"type": "batch", "batches": batch_info}
    elif snap_m and snap_h and snap_m == snap_h:
        proof = {"type": "snapshot", "snapshot_id": snap_m, "batches": batch_info}
    if proof is None:
        return {**base, "status": "observed_only", "comparable": False,
                "message": "数据批次/上游快照不同或未知，仅列两库观察值。",
                "message_code": "provenance_mismatch", "summary": {}, "differences": [], "proof": None}
    comparison = compare_rows(left.get("rows") or [], right.get("rows") or [], abs_tol=abs_tol, rel_tol=rel_tol)
    status = comparison["status"]
    label = "同源快照" if proof["type"] == "snapshot" else "同批次"
    if status == "equal":
        message = f"{label}对账，两库返回记录一致。"
    elif status == "equal_with_rounding":
        message = f"{label}对账，两库返回记录一致（存在浮点舍入差异，最大绝对差 {comparison['max_abs_diff']:.6g}）。"
    else:
        message = f"{label}对账发现两库记录差异。"
    if kind == "custom_sql":
        message = "同一逻辑 SQL 分别校验并执行：" + message
    return {**base, "status": status, "comparable": True, "proof": proof,
            "message": message,
            "summary": {k: v for k, v in comparison.items() if k != "differences"},
            "differences": comparison["differences"]}


def reconciliation_report(
    evidence: list[dict[str, Any]],
    coverage: Any,
    *,
    abs_tol: float = DEFAULT_ABS_TOL,
    rel_tol: float = DEFAULT_REL_TOL,
) -> dict[str, Any]:
    """Build a structured reconciliation report from flattened evidence receipts."""
    groups = _group_evidence(evidence)
    if not groups:
        return {"status": "incomplete", "comparable": False, "message": "未取得两库独立执行的结果，无法完成对账。",
                "message_code": "missing_pair", "items": [], "differences": [], "summary": {}}
    items = [_compare_pair(group, coverage, abs_tol=abs_tol, rel_tol=rel_tol) for group in groups]
    statuses = [item["status"] for item in items]
    if any(status == "incomplete" for status in statuses):
        status = "incomplete"
    elif any(status == "observed_only" for status in statuses):
        status = "observed_only"
    elif any(status == "different" for status in statuses):
        status = "different"
    elif all(status == "equal" for status in statuses):
        status = "equal"
    else:
        status = "equal_with_rounding"
    comparable = all(item["comparable"] for item in items)
    if len(items) == 1:
        message = items[0]["message"]
    else:
        counts = Counter(statuses)
        parts = []
        for key, label in (("equal", "一致"), ("equal_with_rounding", "舍入一致"),
                           ("different", "不一致"), ("observed_only", "仅观察值"), ("incomplete", "无法判定")):
            if counts.get(key):
                parts.append(f"{label} {counts[key]} 项")
        message = f"双库对账共 {len(items)} 项：" + "，".join(parts) + "。"
        if status == "equal":
            message = f"同源对账共 {len(items)} 项，两库返回记录一致。"
        elif status == "different":
            message += " 发现两库记录差异，详见差异明细。"
        elif status == "incomplete":
            message += " 存在未完成或未核实的对账项。"
        else:
            message += " 缺少同源/同批次证明，仅列两库观察值。"
    return {
        "status": status,
        "comparable": comparable,
        "message": message,
        "message_code": status,
        "items": [_item_base(item) for item in items],
        "differences": [dict(item=item.get("id"), **diff) for item in items for diff in item.get("differences", [])][:80],
        "summary": {
            "items": len(items),
            "counts": dict(Counter(statuses)),
            "left_rows": sum(int(item.get("summary", {}).get("rows_left", 0) or 0) for item in items),
            "right_rows": sum(int(item.get("summary", {}).get("rows_right", 0) or 0) for item in items),
            "mismatched_rows": sum(int(item.get("summary", {}).get("mismatched_rows", 0) or 0) for item in items),
        },
    }
