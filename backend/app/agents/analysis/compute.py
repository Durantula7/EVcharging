"""Deterministic computation on authorized evidence. No routing or model calls."""
from __future__ import annotations

from typing import Any

from app.agents.analysis.operators._common import sanitize_obj
from app.agents.analysis.registry import get_operator


ALLOWED_EVIDENCE_KEYS: frozenset[str] = frozenset({
    "evidence_id",
    "scope",
    "window",
    "unit",
    "metric",
    "coverage",
    "rows",
    "status",
    "mode",
    "actual_source",
})


def sanitize_evidence_map(raw_evidence: dict[str, Any] | None) -> dict[str, Any]:
    """Strip any non-whitelisted fields (e.g. sql, trace, ports, tools, credentials)."""
    if not isinstance(raw_evidence, dict):
        return {}
    sanitized: dict[str, Any] = {}
    for key, ev in raw_evidence.items():
        if not isinstance(ev, dict):
            continue
        sanitized[str(key)] = {
            field: ev[field]
            for field in ALLOWED_EVIDENCE_KEYS
            if field in ev
        }
    return sanitized


def compute_finding(
    op_id: str, evidence: dict[str, Any], params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate an explicit operator's inputs and return only verified computation candidates."""
    evidence = sanitize_evidence_map(evidence)
    params = dict(params or {})
    operator = get_operator(op_id)
    finding = {
        "operator_id": op_id, "title": operator.title if operator else "",
        "status": "insufficient", "certified": False, "error": "",
        "rows": [], "facts": {}, "limitations": [], "chart_hint": {}, "need_data": None,
        "metric": params.get("metric") or "", "unit": "", "formula": "",
        "evidence_ids": [item["evidence_id"] for item in evidence.values() if item.get("evidence_id")],
    }
    if not operator:
        return {**finding, "status": "error", "error": "未注册的分析算子。"}
    for key, lo, hi in (("days", 1, 6), ("horizon", 1, 4), ("top_n", 1, 20), ("slot", 1, 96)):
        if key in params and (type(params[key]) is not int or not lo <= params[key] <= hi):
            return {**finding, "error": f"{key} 必须是 {lo} 至 {hi} 之间的整数。"}
    if "common_only" in params and not isinstance(params["common_only"], bool):
        return {**finding, "error": "共同网格条件必须为布尔值。"}
    try:
        need = operator.check_requirements(evidence, params)
        if need is not None:
            return {
                **finding, "need_data": sanitize_obj(need),
                "metric": need.get("metric") or finding["metric"], "unit": need.get("unit") or "",
                "error": need.get("reason") or "缺少指定范围与窗口的完整证据。",
            }
        result = operator.compute(evidence, params)
    except (KeyError, TypeError, ArithmeticError, ValueError) as exc:
        detail = str(exc) if isinstance(exc, ValueError) else "证据字段不足，无法复算该结果。"
        return {**finding, "error": detail}
    return sanitize_obj({
        **finding,
        **{k: result[k] for k in ("rows", "facts", "chart_hint", "metric", "unit", "formula", "limitations")
           if k in result},
        "title": result.get("title") or operator.title, "status": result.get("status") or "ok",
        "certified": bool(result.get("certified", True)),
    })
