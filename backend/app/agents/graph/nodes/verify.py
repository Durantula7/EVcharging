"""Unified verification helpers: NaN/slot sanitization, operator cross-check, and grounded answer gate."""

from __future__ import annotations

import json
import math
import re
from typing import Any

from app.agents.analysis.operators import register_builtin_operators
from app.agents.analysis.registry import get_operator
from app.agents.chart import sanitize_rows, sanitize_value
from app.agents.semantic.dimensions import SHANGHAI_DISTRICTS, STATIC_STREET_TO_DISTRICT

register_builtin_operators()

_SPECULATION_RE = re.compile(
    r"必然|证明了|一定会|原因是|由于|导致|建议扩容|造成|引起|原因在于|归因于|内部推理|<think>"
)
_UNIT_RE_PATTERN = r"kWh|kW|MWh|MW|%|根|辆|台|兆瓦时|兆瓦|千瓦时|千瓦|度电"


def has_non_finite(obj: Any) -> bool:
    if isinstance(obj, float):
        return not math.isfinite(obj)
    if isinstance(obj, dict):
        return any(has_non_finite(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(has_non_finite(v) for v in obj)
    return False


def validate_slot_range(rows: list[dict[str, Any]]) -> tuple[bool, list[Any]]:
    """Verify every `slot` / `target_slot` value in rows lies in `1..96`."""
    invalid: list[Any] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        for skey in ("slot", "target_slot"):
            if skey in row and row[skey] is not None:
                try:
                    sval = int(row[skey])
                    if not (1 <= sval <= 96):
                        invalid.append(sval)
                except (TypeError, ValueError):
                    invalid.append(row[skey])
    return len(invalid) == 0, invalid


def sanitize_and_check_rows(
    raw_rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    """Sanitize NaN/Inf to None and check slot 1..96 bounds."""
    clean_rows = sanitize_rows(list(raw_rows or []))
    no_nan = not has_non_finite(clean_rows)
    slot_ok, invalid_slots = validate_slot_range(clean_rows)
    checks = [
        {
            "name": "no_nan_or_inf",
            "passed": no_nan,
            "detail": "已清除所有 NaN/Inf 为 null" if no_nan else "存在非法浮点值",
        },
        {
            "name": "slot_range_valid",
            "passed": slot_ok,
            "detail": "所有时段位于 1..96" if slot_ok else f"检测到越界时段：{invalid_slots[:5]}",
        },
    ]
    return clean_rows, checks, (no_nan and slot_ok)


def verify_analysis_finding(
    operator_id: str,
    finding: dict[str, Any],
    relevant_evidence: dict[str, Any],
) -> tuple[bool, str]:
    """Independently verify an analysis operator finding against raw/sanitized evidence."""
    op = get_operator(operator_id)
    if op is None:
        return False, f"未注册的分析算子：{operator_id}"
    try:
        ok = bool(op.verify(finding, relevant_evidence))
    except Exception:
        ok = False
    if not ok:
        return False, "发现与源记录无法相互验证，暂不展示结论。"
    return True, "已根据原始证据独立复算并核验通过"


def grounded_answer(
    text: str,
    draft: str,
    rows: list[dict[str, Any]],
    facts: dict[str, Any],
    slots: dict[str, Any],
    unit: str,
) -> bool:
    """Conservative acceptance gate for streamed Main Agent wording. Rejects any hallucination."""
    if not text or len(text) > 900 or _SPECULATION_RE.search(text):
        return False

    clean_rows = sanitize_value(rows[:12]) if isinstance(rows, list) else []
    clean_facts = sanitize_value(facts) if isinstance(facts, dict) else {}
    clean_slots = sanitize_value(slots) if isinstance(slots, dict) else {}
    support = draft + json.dumps([clean_rows, clean_facts, clean_slots], ensure_ascii=False, default=str)

    # 1. No ungrounded Shanghai district or street names
    for name in (*SHANGHAI_DISTRICTS, *STATIC_STREET_TO_DISTRICT):
        if name in text and name not in support:
            return False

    # 2. Required scope from draft must not be silently dropped
    scope = clean_slots.get("grid_id") or clean_slots.get("street") or clean_slots.get("district")
    if scope and str(scope) in draft and str(scope) not in text:
        return False

    # 3. Direction words must match verified draft
    for pattern in (
        "上升|上涨|增加|增长|升高|提高|增幅",
        "下降|下跌|减少|降低|下滑|回落|降幅",
        "持平|不变",
    ):
        if re.search(pattern, text) and not re.search(pattern, draft):
            return False

    if re.search("最低|最少|最小", text) and not re.search("最低|最少|最小", draft):
        return False

    # 4. Unit consistency
    clean = re.sub(r"6\s*关\s*AST", "AST", text).replace(",", "").replace("，", " ")
    allowed_units = set(re.findall(_UNIT_RE_PATTERN, draft + " " + (unit or "")))
    if any(isinstance(row, dict) and any(k.endswith("_kw") for k in row) for row in clean_rows):
        allowed_units.add("kW")
    if any(isinstance(row, dict) and any(k.endswith("_kwh") for k in row) for row in clean_rows):
        allowed_units.add("kWh")
    if not set(re.findall(_UNIT_RE_PATTERN, clean)) <= allowed_units:
        return False
    if unit in ("kW", "kWh", "%") and unit in draft and unit not in text:
        return False

    # 5. Every numeric token in polished answer must exist in supported numbers
    def _numbers(value: str) -> set[float]:
        return {float(n) for n in re.findall(r"(?<![\d.])\d+(?:\.\d+)?", value.replace(",", ""))}

    claimed = _numbers(clean)
    supported = _numbers(support)
    if not claimed or not claimed <= supported:
        return False

    # 6. Exact date, clock time, grid_id, and signed delta preservation
    for pattern in (r"\d{4}-\d{2}-\d{2}", r"\d{1,2}:\d{2}", r"\d+_\d+", r"[+−-]\d+(?:\.\d+)?"):
        if not set(re.findall(pattern, clean)) <= set(re.findall(pattern, support.replace(",", ""))):
            return False

    # 7. Exact (number, unit) pairing preservation
    def _quantities(value: str) -> set[tuple[float, str]]:
        return {
            (float(n), u)
            for n, u in re.findall(r"(\d+(?:\.\d+)?)\s*(" + _UNIT_RE_PATTERN + ")", value.replace(",", ""))
        }

    allowed_q = _quantities(draft)
    for row in clean_rows:
        if not isinstance(row, dict):
            continue
        for key, value in row.items():
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                continue
            for suffix, label in (
                ("_kw", "kW"),
                ("_kwh", "kWh"),
                ("pile_count", "根"),
                ("veh_count", "辆"),
                ("_pct", "%"),
            ):
                if key.endswith(suffix):
                    allowed_q.add((float(value), label))
    if not _quantities(clean) <= allowed_q:
        return False

    # 8. Single-value preservation
    if len(clean_rows) == 1 and clean_facts.get("single_value") is not None:
        try:
            expected_val = float(clean_facts["single_value"]) * (100 if unit in ("%", "ratio") else 1)
        except (TypeError, ValueError):
            return False
        if not any(math.isclose(n, expected_val, abs_tol=0.0051) for n in claimed):
            return False

    # 9. Prevent swapping group identifiers with another row's numbers
    for key in ("build_year", "district", "street", "grid_id"):
        if len({r.get(key) for r in clean_rows if isinstance(r, dict)}) < 2:
            continue
        for row in clean_rows:
            if not isinstance(row, dict):
                continue
            name = str(row.get(key, ""))
            if not name or name not in clean:
                continue
            fragment = clean.split(name, 1)[1]
            for other in clean_rows:
                if isinstance(other, dict) and other.get(key) != row.get(key) and other.get(key):
                    fragment = fragment.split(str(other[key]), 1)[0]
            values = [v for k, v in row.items() if k != key and isinstance(v, (int, float)) and not isinstance(v, bool)]
            if values and not any(math.isclose(n, v, abs_tol=0.0051) for n in _numbers(fragment) for v in values):
                return False

    return True


__all__ = [
    "grounded_answer",
    "has_non_finite",
    "sanitize_and_check_rows",
    "validate_slot_range",
    "verify_analysis_finding",
]
