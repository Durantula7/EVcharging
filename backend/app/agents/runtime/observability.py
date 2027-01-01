"""User-facing agent trace summaries: thoughts, route scores and action digests.

Only public business facts (goals, scopes, metrics, route scores and sanitized
summaries) are placed on Progress items. Internal system prompts, credentials and
raw LLM request payloads are never copied onto the public timeline.
"""

from __future__ import annotations

import copy
import json
from contextvars import ContextVar
from typing import Any

# (parent_call_id, source_kind) for events emitted inside a tool/main decision task.
turn_parent: ContextVar[tuple[str, str] | None] = ContextVar("p2_trace_parent", default=None)
# (subtask_index, subtask_label) for events emitted inside one expanded subtask.
turn_subtask: ContextVar[tuple[int, str] | None] = ContextVar("p2_trace_subtask", default=None)

REASON_CODE_LABELS: dict[str, str] = {
    "eligible": "可入选",
    "not_allowed": "来源约束不允许",
    "shape_unsupported": "查询形状不支持",
    "coverage_uncovered": "数据未覆盖",
    "coverage_unverified": "覆盖证明未通过",
    "over_budget": "预计超出剩余预算",
    "lowest_cost": "综合评分最低",
    "lowest_cost_over_budget": "超预算中评分最低",
    "preferred_source": "偏好来源",
    "preferred_fallback": "偏好回退",
    "explicit_source": "显式指定来源",
    "source_unavailable": "数据源当前不可用",
    "capability_bound": "工具固定业务通道",
    "capability_fixed": "业务工具已绑定通道",
}

_COMPONENT_LABELS = {
    "base_ms": "基础开销",
    "scan_ms": "扫描行代价",
    "join_ms": "JOIN 代价",
    "join_factor": "JOIN 规模系数",
    "custom_sql_ms": "自定义 SQL 代价",
    "cold_start_ms": "冷连接开销",
}

_TOOL_LABELS = {
    "query_data": "业务数据查询",
    "compare_realtime_load": "实时同期对比",
    "analyze_forecast_risk": "预测风险分析",
    "diagnose_fault_window": "故障窗口诊断",
    "analyze_supply_gap": "供需缺口初筛",
    "analyze_curve": "已有曲线分析",
    "answer": "组织回答",
    "clarify": "口径澄清",
}


def clean_thought(text: Any, limit: int = 1000) -> str:
    if not isinstance(text, str):
        return ""
    # Keep paragraph breaks while collapsing repeated spaces and blank lines.
    lines = [" ".join(line.split()) for line in text.replace("\r", "\n").split("\n")]
    value = "\n".join(line for line in lines if line).strip()
    if len(value) > limit:
        return value[: limit - 1] + "…"
    return value


def extract_reasoning(message: Any) -> str:
    """Read native provider reasoning fields when a model returns them."""
    if message is None:
        return ""
    extra = getattr(message, "model_extra", None)
    candidates = [
        getattr(message, "reasoning_content", None),
        getattr(message, "reasoning", None),
        extra.get("reasoning_content") if isinstance(extra, dict) else None,
        extra.get("reasoning") if isinstance(extra, dict) else None,
    ]
    for item in candidates:
        if isinstance(item, str) and item.strip():
            return clean_thought(item, limit=4000)
    return ""


def tool_label(name: str) -> str:
    return _TOOL_LABELS.get(name, name or "工具")


def reason_label(code: Any) -> str:
    return REASON_CODE_LABELS.get(str(code or ""), str(code or "未知原因"))


def compact_route(decision: dict[str, Any] | None) -> dict[str, Any]:
    """JSON-safe, bounded route snapshot for timeline steps."""
    if not isinstance(decision, dict):
        return {}
    keys = (
        "mode", "chosen", "reason_code", "reason", "cost_ms", "score_ms", "cost_source",
        "pressure_ms", "remaining_budget_ms", "budget_exceeded", "cached", "access_path_id",
        "resolved_access_path_id", "hbase_table", "scan_kind", "hbase_connection", "hbase_cold_start_ms",
    )
    out = {k: copy.deepcopy(decision.get(k)) for k in keys if k in decision}
    features = decision.get("features")
    if isinstance(features, dict):
        out["features"] = {
            k: features.get(k)
            for k in ("effective_rows", "workload_class", "window_summary", "custom_sql", "join", "point_kind")
            if k in features
        }
    candidates = []
    for item in decision.get("candidates") or []:
        if not isinstance(item, dict):
            continue
        c_keys = (
            "engine", "eligible", "chosen", "cost_ms", "score_ms", "cost_source", "observed_ms",
            "observed_samples", "pressure_ms", "inflight", "pool_waiting", "pool_wait_ms", "budget_fit",
            "access_path_id", "table", "scan_kind", "connection_state", "cold_start_ms", "cold_start_source",
            "reason_code", "reason", "lookup", "telemetry_key",
        )
        cand = {k: copy.deepcopy(item.get(k)) for k in c_keys if k in item}
        if isinstance(item.get("components"), dict):
            cand["components"] = {k: v for k, v in item["components"].items() if isinstance(v, (int, float))}
        candidates.append(cand)
    out["candidates"] = candidates
    return json.loads(json.dumps(out, ensure_ascii=False, default=str))


_PUBLIC_ARG_KEYS = (
    "objective", "metric", "intent", "group_by", "partition_by", "stats", "top_n", "direction",
    "method", "horizon", "baseline_days", "window_mode", "op", "threshold", "count_of", "compare_districts",
    "experiment",
)


def public_arguments(args: dict[str, Any] | None, source: Any = None) -> dict[str, Any]:
    """Whitelisted tool arguments safe for display (never SQL secrets/prompts)."""
    if not isinstance(args, dict):
        return {}
    out: dict[str, Any] = {}
    for key in _PUBLIC_ARG_KEYS:
        if key in args and args[key] not in (None, "", [], {}):
            value = copy.deepcopy(args[key])
            if key == "objective" and isinstance(value, str) and len(value) > 160:
                value = value[:159] + "…"
            out[key] = value
    scope = args.get("scope")
    if isinstance(scope, dict):
        clean_scope = {k: v for k, v in scope.items() if v not in (None, "", [], {})}
        if clean_scope:
            out["scope"] = clean_scope
    # Standard-metric delegations sometimes place scope fields flat in arguments.
    flat_scope = {k: args[k] for k in ("date", "date_range", "slot", "slot_window", "district", "street", "grid_id")
                  if k in args and args[k] not in (None, "", [], {})}
    if flat_scope:
        merged = {**flat_scope, **(out.get("scope") or {})}
        out["scope"] = merged
    src = None
    if isinstance(source, dict):
        src = source
    elif source is not None and hasattr(source, "model_dump"):
        src = source.model_dump()
    if isinstance(src, dict):
        clean_src = {k: v for k, v in src.items() if v not in (None, "", [], {})}
        if clean_src:
            out["source"] = clean_src
    return out


def _scope_text(scope: dict[str, Any]) -> str:
    parts = []
    region = scope.get("street") or scope.get("district") or (f"网格 {scope['grid_id']}" if scope.get("grid_id") else "")
    parts.append(str(region or "全市"))
    if scope.get("date"):
        parts.append(str(scope["date"]))
    elif scope.get("date_range"):
        dr = scope["date_range"]
        parts.append(f"{dr[0]} 至 {dr[-1]}" if isinstance(dr, list) and len(dr) >= 2 else str(dr))
    if scope.get("slot") is not None:
        parts.append(f"第 {scope['slot']} 段")
    elif scope.get("slot_window"):
        sw = scope["slot_window"]
        parts.append(f"第 {sw[0]}–{sw[-1]} 段" if isinstance(sw, list) and len(sw) >= 2 else str(sw))
    return " · ".join(parts)


def summarize_arguments(args: dict[str, Any] | None) -> str:
    """One-line digest of tool/plan arguments for step detail."""
    if not isinstance(args, dict) or not args:
        return ""
    parts = []
    scope = args.get("scope") if isinstance(args.get("scope"), dict) else args
    loc = scope.get("street") or scope.get("district") or (f"网格{scope['grid_id']}" if scope.get("grid_id") else "全市")
    parts.append(str(loc))
    if scope.get("date"):
        parts.append(str(scope["date"]))
    elif scope.get("date_range") and isinstance(scope["date_range"], list) and len(scope["date_range"]) >= 2:
        parts.append(f"{scope['date_range'][0]}~{scope['date_range'][1]}")
    if scope.get("slot") is not None:
        parts.append(f"第{scope['slot']}段")
    elif scope.get("slot_window") and isinstance(scope["slot_window"], list) and len(scope["slot_window"]) >= 2:
        parts.append(f"{scope['slot_window'][0]}-{scope['slot_window'][1]}段")
    if args.get("metric"):
        parts.append(f"指标 {args['metric']}")
    if args.get("intent"):
        parts.append(f"意图 {args['intent']}")
    if args.get("stats"):
        stats = args["stats"]
        parts.append("统计 " + "/".join(map(str, stats if isinstance(stats, list) else [stats])))
    if args.get("group_by"):
        gb = args["group_by"]
        parts.append("分组 " + ",".join(map(str, gb if isinstance(gb, list) else [gb])))
    if args.get("top_n"):
        parts.append(f"Top {args['top_n']}")
    if args.get("method"):
        parts.append(f"方式 {args['method']}")
    src = args.get("source") if isinstance(args.get("source"), dict) else {}
    if src.get("required"):
        parts.append(f"限定 {src['required']}")
    elif src.get("preferred"):
        parts.append(f"偏好 {src['preferred']}")
    elif src.get("exclude"):
        parts.append("排除 " + "/".join(map(str, src["exclude"])))
    return " · ".join(parts)


def summarize_main_decision(raw: Any) -> str:
    if not isinstance(raw, dict):
        return ""
    action = raw.get("action")
    calls = raw.get("calls") if isinstance(raw.get("calls"), list) else None
    if action == "call" or (calls is not None and action is None):
        items = calls or []
        bits = []
        for item in items[:3]:
            if not isinstance(item, dict):
                continue
            name = str(item.get("tool") or "工具")
            label = tool_label(name)
            digest = summarize_arguments(item.get("arguments"))
            bits.append(f"{label}（{digest}）" if digest and name in ("query_data",) else label)
        more = f" 等 {len(items)} 个动作" if len(items) > 3 else ""
        return f"决定调用 {'、'.join(bit for bit in bits if bit)}{more}"
    if action == "answer":
        refs = raw.get("refs") or []
        return f"证据已足够，整理最终回答（引用 {len(refs)} 项结果）"
    if action == "boundary":
        return "判定当前范围超出可核验边界，准备边界说明"
    if action == "clarify":
        clarify = raw.get("clarify") or {}
        q = clarify.get("question") if isinstance(clarify, dict) else ""
        return f"关键条件需确认：{q}" if q else "关键口径存在歧义，向用户发起澄清"
    return ""


def describe_component(key: str) -> str:
    return _COMPONENT_LABELS.get(key, key)
