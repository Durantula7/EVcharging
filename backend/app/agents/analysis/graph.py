"""Isolated Analysis Sub-Agent graphs.

Physical isolation contract:
Analysis nodes deliberately omit database ports, tool registries, credentials,
and SQL. They accept ONLY sanitized evidence dicts containing whitelisted keys
and execute 100% deterministic Python computations via registered operators.
"""
from __future__ import annotations

import json
from typing import Any, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph

from app.agents.analysis.operators import register_builtin_operators
from app.agents.analysis.operators._common import sanitize_obj
from app.agents.analysis.registry import get_operator
from app.agents.llm import generate_json

register_builtin_operators()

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

_LEGACY_GOAL_MAP: dict[str, tuple[str, dict[str, Any]]] = {
    "compare": ("period_compare", {"common_only": False}),
    "common": ("period_compare", {"common_only": True}),
    "risk": ("forecast_risk", {}),
    "current": ("multi_compare", {"mode": "current"}),
    "fault_window": ("fault_missing", {}),
    "data_quality": ("fault_missing", {}),
}

_COMMON_SAMPLE_CUES: tuple[str, ...] = (
    "样本",
    "缺测",
    "影响",
    "缺失",
    "可比",
    "同一批",
    "固定",
    "剔除",
    "共同",
)


class AnalysisState(TypedDict, total=False):
    """Strictly isolated state for the Analysis Sub-Agent (NO ports/tools/SQL/credentials)."""

    # Unified analysis graph fields
    question: str
    operator_id: str
    params: dict[str, Any]
    evidence: dict[str, Any]
    attempt: int
    resolved_operator_id: str
    resolved_params: dict[str, Any]
    suggested_by: str
    finding: dict[str, Any]
    # Legacy build_analysis_graph() fields kept until Wave 2 migrates dispatch.py
    goal: str
    method: str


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


def _auto_select_operator(
    question: str,
    evidence: dict[str, Any],
    params: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    eff_params = dict(params)
    q = (question or "").strip()

    all_first_rows: list[dict[str, Any]] = []
    for ev in evidence.values():
        rows = ev.get("rows")
        if isinstance(rows, list) and rows and isinstance(rows[0], dict):
            all_first_rows.append(rows[0])

    # 1. Schema / evidence-key driven selection
    if "forecast" in evidence or any(
        any(k in r for k in ("predicted_charge_load_kw", "predicted_kw", "overload_threshold", "queue_threshold"))
        for r in all_first_rows
    ):
        return "forecast_risk", eff_params

    if (
        "quality" in evidence
        or "capacity" in evidence
        or any(
            any(k in r for k in ("metric_key", "missing_power_count", "normal_capacity_kw", "all_capacity_kw"))
            for r in all_first_rows
        )
    ):
        return "fault_missing", eff_params

    if (
        "gap" in evidence
        or "idle" in evidence
        or any(any(k in r for k in ("gap_score", "idle_score", "high_gap_grid_count")) for r in all_first_rows)
    ):
        return "supply_gap", eff_params

    if "details" in evidence:
        eff_params.setdefault("common_only", True)
        return "period_compare", eff_params

    if "history" in evidence and len(evidence["history"].get("rows") or []) >= 2:
        return "period_compare", eff_params

    # 2. Question intent cues when schema alone is generic
    if any(k in q for k in ("过载", "排队", "预测风险", "预警")):
        return "forecast_risk", eff_params
    if any(k in q for k in ("故障窗口", "缺测", "数据质量", "容量双口径", "为何异常", "异常原因")):
        return "fault_missing", eff_params
    if any(k in q for k in ("扩容", "供需缺口", "缺口", "闲置桩", "空闲桩")):
        return "supply_gap", eff_params
    if any(k in q for k in ("同期", "环比", "共同网格", "固定样本", "前五天", "前5天", "前三天", "前3天")):
        return "period_compare", eff_params

    # 3. Generic cross-entity comparison or single current-window summary
    total_rows = sum(len(ev.get("rows") or []) for ev in evidence.values())
    if "latest" in evidence and len(evidence) == 1 and total_rows == 1:
        eff_params.setdefault("mode", "current")
    return "multi_compare", eff_params


def _make_finding(
    *,
    operator_id: str,
    title: str,
    status: str,
    rows: list[dict[str, Any]] | None = None,
    facts: dict[str, Any] | None = None,
    limitations: list[str] | None = None,
    evidence_ids: list[str] | None = None,
    unit: str = "",
    metric: str = "",
    formula: str = "",
    certified: bool = True,
    chart_hint: dict[str, Any] | None = None,
    need_data: dict[str, Any] | None = None,
    error: str = "",
) -> dict[str, Any]:
    return {
        "operator_id": operator_id,
        "title": title,
        "status": status,
        "rows": sanitize_obj(rows if rows is not None else []),
        "facts": sanitize_obj(facts if facts is not None else {}),
        "limitations": list(limitations or []),
        "evidence_ids": list(evidence_ids or []),
        "unit": str(unit or ""),
        "metric": str(metric or ""),
        "formula": str(formula or ""),
        "certified": bool(certified),
        "chart_hint": sanitize_obj(chart_hint if chart_hint is not None else {}),
        "need_data": sanitize_obj(need_data) if need_data is not None else None,
        "error": str(error or ""),
    }


async def select_operator(
    state: AnalysisState,
    config: RunnableConfig,
) -> dict[str, Any]:
    """Resolve explicit or auto operator_id; optionally let LLM suggest `common_only` for period_compare."""
    evidence = sanitize_evidence_map(state.get("evidence"))
    question = str(state.get("question") or "")
    params = dict(state.get("params") or {})
    raw_op = str(state.get("operator_id") or state.get("goal") or "auto").strip()
    attempt = int(state.get("attempt") or 1)

    if raw_op in _LEGACY_GOAL_MAP:
        op_id, defaults = _LEGACY_GOAL_MAP[raw_op]
        for k, v in defaults.items():
            params.setdefault(k, v)
    elif not raw_op or raw_op == "auto":
        op_id, params = _auto_select_operator(question, evidence, params)
    else:
        op_id = raw_op

    suggested_by = "template"
    cfg = (config or {}).get("configurable") or {}
    # Strictly only read llm_client — ignore any other keys in config.
    client = cfg.get("llm_client")

    if (
        op_id == "period_compare"
        and attempt == 1
        and client
        and getattr(client, "is_configured", False)
    ):
        payload = {
            "question": question,
            "operator_id": op_id,
            "common_only": bool(params.get("common_only")),
            "evidence_coverage": {k: e.get("coverage") for k, e in evidence.items()},
        }
        try:
            suggestion = await generate_json(
                '选择同期比较口径，只返回 {"common_only":true或false,"need_data":"details"或null}。'
                "默认按各日有效观测汇总比较；只有问题明确要求固定样本、共同网格、控制缺测或评估缺测影响时"
                "才设 common_only=true（缺少网格明细时返回 need_data=\"details\"）。"
                "禁止查询数据、输出 SQL 或计算任何数值。",
                json.dumps(payload, ensure_ascii=False),
                client=client,
                max_tokens=160,
                purpose="analysis",
            )
        except Exception:
            suggestion = None

        if isinstance(suggestion, dict):
            wants_common = (
                suggestion.get("common_only") is True
                or suggestion.get("method") == "common"
                or suggestion.get("need_data") == "details"
            )
            wants_observed = (
                suggestion.get("common_only") is False
                or suggestion.get("method") == "compare"
            )
            if params.get("common_only"):
                suggested_by = "llm" if wants_common else "template"
            elif wants_common and any(cue in question for cue in _COMMON_SAMPLE_CUES):
                params["common_only"] = True
                suggested_by = "llm"
            elif wants_observed:
                params["common_only"] = False
                suggested_by = "llm"

    return {
        "evidence": evidence,
        "resolved_operator_id": op_id,
        "resolved_params": params,
        "suggested_by": suggested_by,
    }


def check_or_compute(state: AnalysisState) -> dict[str, Any]:
    """Validate operator requirements (emitting need_data if needed) or run deterministic compute."""
    evidence = sanitize_evidence_map(state.get("evidence"))
    op_id = str(state.get("resolved_operator_id") or state.get("operator_id") or "").strip()
    params = dict(state.get("resolved_params") or state.get("params") or {})
    evidence_ids = [
        str(e["evidence_id"])
        for e in evidence.values()
        if isinstance(e, dict) and e.get("evidence_id")
    ]

    op = get_operator(op_id)
    if op is None:
        return {
            "finding": _make_finding(
                operator_id=op_id,
                title="",
                status="error",
                evidence_ids=evidence_ids,
                metric=str(params.get("metric") or ""),
                certified=False,
                error=f"未注册的分析算子：{op_id or 'unknown'}。",
            )
        }

    # Check if any provided evidence is itself not ok (unless operator can request missing details)
    need_data = op.check_requirements(evidence, params)
    if need_data is not None:
        return {
            "finding": _make_finding(
                operator_id=op.op_id,
                title=op.title,
                status="insufficient",
                evidence_ids=evidence_ids,
                unit=str(
                    need_data.get("unit")
                    or next((e.get("unit") for e in evidence.values() if e.get("unit")), "")
                ),
                metric=str(need_data.get("metric") or params.get("metric") or ""),
                certified=True,
                need_data=need_data,
                error=str(need_data.get("reason") or "需要同一范围与窗口的网格级有效记录明细。"),
            )
        }

    try:
        result = op.compute(evidence, params)
    except (KeyError, TypeError, ArithmeticError, ValueError) as exc:
        detail = str(exc) if isinstance(exc, ValueError) else "证据字段不足，无法复算该结果。"
        return {
            "finding": _make_finding(
                operator_id=op.op_id,
                title=op.title,
                status="insufficient",
                evidence_ids=evidence_ids,
                metric=str(params.get("metric") or ""),
                certified=False,
                error=detail,
            )
        }

    return {
        "finding": _make_finding(
            operator_id=op.op_id,
            title=str(result.get("title") or op.title),
            status=str(result.get("status") or "ok"),
            rows=list(result.get("rows") or []),
            facts=dict(result.get("facts") or {}),
            limitations=list(result.get("limitations") or []),
            evidence_ids=evidence_ids,
            unit=str(result.get("unit") or ""),
            metric=str(result.get("metric") or ""),
            formula=str(result.get("formula") or ""),
            certified=bool(result.get("certified", True)),
            chart_hint=dict(result.get("chart_hint") or {}),
            need_data=None,
            error="",
        )
    }


def build_unified_analysis_graph():
    """Build the unified isolated Analysis Sub-Agent graph (`select_operator -> check_or_compute -> END`)."""
    graph = StateGraph(AnalysisState)
    graph.add_node("select_operator", select_operator)
    graph.add_node("check_or_compute", check_or_compute)
    graph.add_edge(START, "select_operator")
    graph.add_edge("select_operator", "check_or_compute")
    graph.add_edge("check_or_compute", END)
    return graph.compile(checkpointer=False, name="unified_analysis_agent")


def build_analysis_graph():
    """Backward-compatible alias returning the unified isolated Analysis Sub-Agent graph."""
    return build_unified_analysis_graph()


__all__ = [
    "ALLOWED_EVIDENCE_KEYS",
    "AnalysisState",
    "build_analysis_graph",
    "build_unified_analysis_graph",
    "check_or_compute",
    "sanitize_evidence_map",
    "select_operator",
]
