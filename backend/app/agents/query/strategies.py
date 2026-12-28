"""Unified stateless Query Sub-Agent strategies, execution, self-repair, and coverage inspection.

Consolidates all read-only data acquisition across the 4 registered tools:
- `realtime_stats`  (completed realtime window, alerts, rules, timeseries, overview)
- `forecast_lookup` (published forecast with load + charging_veh + pile_cnt + capacity + thresholds, series, overview, alerts, rules)
- `hbase_lookup`    (street 96-slot curve with gap filling, street daily, grid latest snapshot)
- `hive_query`      (multi-day same-slot history & grid details for ANY valid metric, certified QuerySpec DSL fast-path, controlled model_sql + 6-gate AST + 1-shot self-repair)
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from langchain_core.runnables import RunnableConfig

from app.agents.context import retrieve_relevant_tables
from app.agents.guard import validate_sql_ast
from app.agents.lexicon import (
    VALID_DATE_MAX,
    VALID_DATE_MIN,
    ExtractedSlots,
    extract_slots,
)
from app.agents.llm import FALLBACK_NOTICE, LLMClient, generate_json, probe_json_mode
from app.agents.playbooks.realtime_risk import compute_next_windows
from app.agents.query.sql import bind_generated_sql
from app.agents.query.state import EvidenceRecord, QueryState, QueryTaskInput
from app.agents.semantic.catalog import TABLE_CATALOG
from app.agents.semantic.compiler import compile_queryspec
from app.agents.semantic.dimensions import STATIC_STREET_TO_DISTRICT, normalize_district
from app.agents.semantic.dsl import QuerySpec
from app.agents.semantic.metrics import METRIC_REGISTRY, get_metric
from app.agents.semantic.parser import parse_rule_based, parse_to_queryspec
from app.agents.settings import AgentSettings, get_agent_settings
from app.agents.tools import BaseAgentTool, build_default_tool_registry
from app.schemas.common import SHANGHAI_TZ

ENGINES: dict[str, str] = {
    "realtime_stats": "realtime",
    "forecast_lookup": "forecast",
    "hive_query": "hive",
    "hbase_lookup": "hbase",
}

_FORBIDDEN_OBJECT_RE = re.compile(
    r"(mysql\.user|information_schema|performance_schema|\bsys\.[a-z_]+|"
    r"\bdrop\s+table|\bdelete\s+from|\bupdate\s+\w+\s+set|\binsert\s+into|"
    r"\balter\s+table|\btruncate\s+table|\bsleep\s*\(|\bload_file\s*\()",
    re.IGNORECASE,
)

_OPEN_SQL_CUES: tuple[str, ...] = (
    "建成年份",
    "建设年份",
    "使用年限",
    "build_year",
    "v2g",
    "v2g_capable",
    "运营商",
    "operator",
    "充电站",
    "站点",
    "station_id",
    "换电站",
    "swap_station",
)

_FORECAST_CUES: tuple[str, ...] = (
    "预测",
    "回测",
    "过载",
    "排队",
    "wape",
    "mae",
    "rmse",
    "误差带",
    "未来四窗",
    "未来4",
    "下一时段",
    "下个时段",
    "预警",
)

_REALTIME_CUES: tuple[str, ...] = (
    "实时",
    "最新完整窗口",
    "最新窗口",
    "已完成窗口",
    "刚结束",
    "当前窗口",
    "断流",
    "实时告警",
)

_COMPLETED_WINDOW_CUES: tuple[str, ...] = (
    "最新完整窗口",
    "最新窗口",
    "已完成窗口",
    "刚结束",
    "当前窗口",
    "最新负荷",
    "最新充电负荷",
    "最新充电量",
    "最新车流",
    "最新充电车",
    "现在的负荷",
    "当前负荷",
)

_HBASE_CURVE_CUES: tuple[str, ...] = (
    "曲线",
    "点查",
    "快照",
    "hbase",
    "全天负荷",
    "全天充电负荷",
    "96时段",
    "96段",
)


@dataclass(frozen=True)
class _HistoryMetricSpec:
    key: str
    label: str
    unit: str
    missing_col: str
    valid_expr: str
    summary_expr: str
    detail_select: str
    formula: str


_HISTORY_METRICS: dict[str, _HistoryMetricSpec] = {
    "charge_load_kw": _HistoryMetricSpec(
        key="charge_load_kw",
        label="充电负荷",
        unit="kW",
        missing_col="missing_power",
        valid_expr="p.missing_power = 0 AND p.charge_load_kw IS NOT NULL",
        summary_expr="SUM(CASE WHEN p.missing_power = 0 AND p.charge_load_kw IS NOT NULL THEN p.charge_load_kw END) AS charge_load_kw",
        detail_select="p.grid_id, p.charge_load_kw, p.missing_power",
        formula="SUM(charge_load_kw) WHERE missing_power = 0",
    ),
    "energy_kwh": _HistoryMetricSpec(
        key="energy_kwh",
        label="充电量",
        unit="kWh",
        missing_col="missing_power",
        valid_expr="p.missing_power = 0 AND p.charge_load_kw IS NOT NULL",
        summary_expr=(
            "SUM(CASE WHEN p.missing_power = 0 AND p.charge_load_kw IS NOT NULL THEN p.charge_load_kw END) * 0.25 AS energy_kwh, "
            "SUM(CASE WHEN p.missing_power = 0 AND p.charge_load_kw IS NOT NULL THEN p.charge_load_kw END) AS charge_load_kw"
        ),
        detail_select=(
            "p.grid_id, "
            "CASE WHEN p.missing_power = 0 AND p.charge_load_kw IS NOT NULL THEN p.charge_load_kw * 0.25 END AS energy_kwh, "
            "p.charge_load_kw, p.missing_power"
        ),
        formula="SUM(charge_load_kw) * 0.25 WHERE missing_power = 0",
    ),
    "veh_count": _HistoryMetricSpec(
        key="veh_count",
        label="车流量",
        unit="辆",
        missing_col="missing_vehicle",
        valid_expr="p.missing_vehicle = 0 AND p.veh_count IS NOT NULL",
        summary_expr="SUM(CASE WHEN p.missing_vehicle = 0 AND p.veh_count IS NOT NULL THEN p.veh_count END) AS veh_count",
        detail_select="p.grid_id, p.veh_count, p.missing_vehicle",
        formula="SUM(veh_count) WHERE missing_vehicle = 0",
    ),
    "charging_veh_count": _HistoryMetricSpec(
        key="charging_veh_count",
        label="充电车辆数",
        unit="辆",
        missing_col="missing_vehicle",
        valid_expr="p.missing_vehicle = 0 AND p.charging_veh_count IS NOT NULL",
        summary_expr="SUM(CASE WHEN p.missing_vehicle = 0 AND p.charging_veh_count IS NOT NULL THEN p.charging_veh_count END) AS charging_veh_count",
        detail_select="p.grid_id, p.charging_veh_count, p.missing_vehicle",
        formula="SUM(charging_veh_count) WHERE missing_vehicle = 0",
    ),
    "load_ratio": _HistoryMetricSpec(
        key="load_ratio",
        label="负载率",
        unit="ratio",
        missing_col="missing_power",
        valid_expr="p.missing_power = 0 AND p.charge_load_kw IS NOT NULL AND p.capacity_kw > 0",
        summary_expr=(
            "SUM(CASE WHEN p.missing_power = 0 AND p.charge_load_kw IS NOT NULL AND p.capacity_kw > 0 THEN p.charge_load_kw END) "
            "/ NULLIF(SUM(CASE WHEN p.missing_power = 0 AND p.charge_load_kw IS NOT NULL AND p.capacity_kw > 0 THEN p.capacity_kw END), 0) AS load_ratio, "
            "SUM(CASE WHEN p.missing_power = 0 AND p.charge_load_kw IS NOT NULL THEN p.charge_load_kw END) AS charge_load_kw, "
            "SUM(CASE WHEN p.missing_power = 0 AND p.charge_load_kw IS NOT NULL THEN p.capacity_kw END) AS capacity_kw"
        ),
        detail_select=(
            "p.grid_id, "
            "CASE WHEN p.missing_power = 0 AND p.charge_load_kw IS NOT NULL AND p.capacity_kw > 0 "
            "THEN p.charge_load_kw / NULLIF(p.capacity_kw, 0) END AS load_ratio, "
            "p.charge_load_kw, p.capacity_kw, p.missing_power"
        ),
        formula="SUM(charge_load_kw) / NULLIF(SUM(capacity_kw), 0)",
    ),
    "avg_charge_load_kw": _HistoryMetricSpec(
        key="avg_charge_load_kw",
        label="平均充电负荷",
        unit="kW",
        missing_col="missing_power",
        valid_expr="p.missing_power = 0 AND p.charge_load_kw IS NOT NULL",
        summary_expr="AVG(CASE WHEN p.missing_power = 0 AND p.charge_load_kw IS NOT NULL THEN p.charge_load_kw END) AS avg_charge_load_kw",
        detail_select="p.grid_id, p.charge_load_kw AS avg_charge_load_kw, p.missing_power",
        formula="AVG(charge_load_kw) WHERE missing_power = 0",
    ),
    "station_load_kw": _HistoryMetricSpec(
        key="station_load_kw",
        label="场站充电负荷",
        unit="kW",
        missing_col="missing_power",
        valid_expr="p.missing_power = 0 AND p.station_load_kw IS NOT NULL",
        summary_expr="SUM(CASE WHEN p.missing_power = 0 AND p.station_load_kw IS NOT NULL THEN p.station_load_kw END) AS station_load_kw",
        detail_select="p.grid_id, p.station_load_kw, p.missing_power",
        formula="SUM(station_load_kw) WHERE missing_power = 0",
    ),
    "pv_gen_kw": _HistoryMetricSpec(
        key="pv_gen_kw",
        label="光伏出力",
        unit="kW",
        missing_col="missing_power",
        valid_expr="p.missing_power = 0 AND p.pv_gen_kw IS NOT NULL",
        summary_expr="SUM(CASE WHEN p.missing_power = 0 AND p.pv_gen_kw IS NOT NULL THEN p.pv_gen_kw END) AS pv_gen_kw",
        detail_select="p.grid_id, p.pv_gen_kw, p.missing_power",
        formula="SUM(pv_gen_kw) WHERE missing_power = 0",
    ),
    "pile_occupied": _HistoryMetricSpec(
        key="pile_occupied",
        label="占用桩数",
        unit="根",
        missing_col="missing_pile",
        valid_expr="p.missing_pile = 0 AND p.pile_occupied IS NOT NULL",
        summary_expr="SUM(CASE WHEN p.missing_pile = 0 AND p.pile_occupied IS NOT NULL THEN p.pile_occupied END) AS pile_occupied",
        detail_select="p.grid_id, p.pile_occupied, p.missing_pile",
        formula="SUM(pile_occupied) WHERE missing_pile = 0",
    ),
}

_UNIT_BY_METRIC: dict[str, str] = {
    **{k: v.unit for k, v in METRIC_REGISTRY.items()},
    **{k: v.unit for k, v in _HISTORY_METRICS.items()},
}


def emit_step(*args: Any, **kwargs: Any) -> dict[str, Any]:
    from app.agents.graph.events import emit_step as _real_emit_step

    return _real_emit_step(*args, **kwargs)


def emit_trace(trace_step: dict[str, Any]) -> dict[str, Any]:
    from app.agents.graph.events import emit_trace as _real_emit_trace

    return _real_emit_trace(trace_step)


def upsert_step(steps: list[dict[str, Any]] | None, step: dict[str, Any]) -> list[dict[str, Any]]:
    from app.agents.graph.events import upsert_step as _real_upsert_step

    return _real_upsert_step(steps, step)


def _resolve_tools(configurable: dict[str, Any]) -> dict[str, BaseAgentTool]:
    tools = configurable.get("tools")
    if isinstance(tools, dict) and tools:
        return tools
    return build_default_tool_registry(ports=configurable.get("ports"))


def _resolve_settings(configurable: dict[str, Any]) -> AgentSettings:
    settings = configurable.get("settings")
    return settings if isinstance(settings, AgentSettings) else get_agent_settings()


def _resolve_llm_client(configurable: dict[str, Any], settings: AgentSettings) -> LLMClient:
    if "llm_client" in configurable:
        client = configurable.get("llm_client")
        return client if isinstance(client, LLMClient) else LLMClient(enabled=False)
    return LLMClient.from_settings(settings)


def _remaining_seconds(configurable: dict[str, Any], default_budget: float = 10.0) -> float:
    deadline = configurable.get("deadline")
    if isinstance(deadline, (int, float)):
        return min(10.0, float(deadline) - time.monotonic())
    return default_budget


def _slots_to_dict(slots: ExtractedSlots) -> dict[str, Any]:
    return {
        "district": slots.district,
        "street": slots.street,
        "grid_id": slots.grid_id,
        "metric": slots.metric,
        "slot": slots.slot,
        "data_date": slots.data_date,
        "threshold": slots.threshold,
        "top_n": slots.top_n,
        "compare_districts": list(slots.compare_districts),
        "date_out_of_range": slots.date_out_of_range,
        "slot_window": list(slots.slot_window) if slots.slot_window else None,
        "time_explicit": slots.time_explicit,
        "metric_ambiguous": slots.metric_ambiguous,
        "street_candidates": list(slots.street_candidates),
        "count_of": slots.count_of,
        "op": slots.op,
    }


def _normalize_metric_key(raw: Any) -> str | None:
    """Normalize a canonical metric key or Chinese metric alias to a known key; return None if unrecognized."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if text in METRIC_REGISTRY or text in _HISTORY_METRICS:
        return text
    lower = text.lower()
    if lower in METRIC_REGISTRY or lower in _HISTORY_METRICS:
        return lower
    for key, mdef in METRIC_REGISTRY.items():
        if mdef.label == text:
            return key
    for key, hdef in _HISTORY_METRICS.items():
        if hdef.label == text:
            return key
    extracted = extract_slots(text).metric
    if extracted and (extracted in METRIC_REGISTRY or extracted in _HISTORY_METRICS):
        return extracted
    return None


_CITY_SCOPE_TOKENS: frozenset[str] = frozenset({"全市", "上海", "上海市", "all", "city", "shanghai"})


def _as_dict(raw: Any) -> dict[str, Any]:
    return dict(raw) if isinstance(raw, dict) else {}


def _safe_int(value: Any, default: int | None = None) -> int | None:
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else default
    text = str(value).strip()
    if not text:
        return default
    try:
        return int(text)
    except ValueError:
        try:
            fval = float(text)
            return int(fval) if math.isfinite(fval) and fval.is_integer() else default
        except ValueError:
            return default


def _safe_float(value: Any, default: float | None = None) -> float | None:
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        fval = float(value)
        return fval if math.isfinite(fval) else default
    text = str(value).strip()
    if not text:
        return default
    try:
        fval = float(text)
        return fval if math.isfinite(fval) else default
    except ValueError:
        return default


def _safe_slot_int(value: Any, default: int | None = None) -> int | None:
    parsed = _safe_int(value)
    if parsed is not None:
        return parsed if 1 <= parsed <= 96 else default
    if isinstance(value, str) and value.strip():
        inferred = extract_slots(value).slot
        if inferred is not None and 1 <= inferred <= 96:
            return inferred
    return default


def _normalize_scope_param(raw: Any) -> dict[str, str]:
    """Normalize LLM-originated scope (dict or string like '全市' / '杨浦区') safely into a dict."""
    if isinstance(raw, dict):
        out: dict[str, str] = {}
        for key in ("district", "street", "grid_id"):
            val = raw.get(key)
            if val is None:
                continue
            text = str(val).strip()
            if not text or text.lower() in _CITY_SCOPE_TOKENS:
                continue
            if key == "district":
                out[key] = normalize_district(text) or text
            else:
                out[key] = text
        return out
    if isinstance(raw, str):
        text = raw.strip()
        if not text or text.lower() in _CITY_SCOPE_TOKENS:
            return {}
        parsed = extract_slots(text)
        out = {}
        for key in ("district", "street", "grid_id"):
            val = getattr(parsed, key, None)
            if val:
                out[key] = str(val)
        return out
    return {}


def _merge_slots_with_extra(slots: ExtractedSlots, extra: dict[str, Any]) -> ExtractedSlots:
    """Apply explicit scope/metric/date/slot overrides from extra_params onto ExtractedSlots."""
    safe_extra = _as_dict(extra)
    raw_scope = safe_extra.get("scope")
    is_explicit_city = isinstance(raw_scope, str) and raw_scope.strip().lower() in _CITY_SCOPE_TOKENS
    scope = _normalize_scope_param(raw_scope)
    if is_explicit_city:
        district = None
        street = None
        grid_id = None
    else:
        district_raw = scope.get("district") or safe_extra.get("district") or slots.district
        if isinstance(district_raw, str) and district_raw.strip().lower() in _CITY_SCOPE_TOKENS:
            district = None
        else:
            district = normalize_district(str(district_raw)) or (str(district_raw).strip() if district_raw else None)
        street = str(scope.get("street") or safe_extra.get("street") or slots.street or "").strip() or None
        grid_id = str(scope.get("grid_id") or safe_extra.get("grid_id") or slots.grid_id or "").strip() or None
        if street and not district and street in STATIC_STREET_TO_DISTRICT:
            district = STATIC_STREET_TO_DISTRICT[street]

    date_override = safe_extra.get("date") or safe_extra.get("data_date")
    data_date = slots.data_date
    date_oor = slots.date_out_of_range
    if date_override and not isinstance(date_override, (dict, list, bool)):
        d_str = str(date_override).strip()[:10]
        if VALID_DATE_MIN <= d_str <= VALID_DATE_MAX:
            data_date = d_str
            date_oor = None
        elif re.fullmatch(r"\d{4}-\d{2}-\d{2}", d_str):
            data_date = None
            date_oor = d_str

    slot = _safe_slot_int(safe_extra.get("slot"), slots.slot)

    extra_metric = _normalize_metric_key(safe_extra.get("metric"))
    metric = extra_metric or slots.metric
    parsed_top_n = _safe_int(safe_extra.get("top_n"))
    top_n = parsed_top_n if parsed_top_n is not None and parsed_top_n > 0 else slots.top_n

    return ExtractedSlots(
        district=district,
        street=street,
        metric=metric,
        slot=slot,
        data_date=data_date,
        threshold=slots.threshold,
        top_n=top_n,
        grid_id=grid_id,
        compare_districts=list(slots.compare_districts),
        date_out_of_range=date_oor,
        slot_window=slots.slot_window,
        time_explicit=slots.time_explicit or slot is not None,
        metric_ambiguous=False if extra_metric else slots.metric_ambiguous,
        street_candidates=list(slots.street_candidates),
        count_of=slots.count_of,
        op=slots.op,
    )


def _extract_scope(slots: ExtractedSlots, extra: dict[str, Any]) -> dict[str, str]:
    safe_extra = _as_dict(extra)
    raw_scope = safe_extra.get("scope")
    if isinstance(raw_scope, dict):
        return _normalize_scope_param(raw_scope)
    if isinstance(raw_scope, str):
        if raw_scope.strip().lower() in _CITY_SCOPE_TOKENS:
            return {}
        parsed = _normalize_scope_param(raw_scope)
        if parsed:
            return parsed
    scope: dict[str, str] = {}
    for key in ("district", "street", "grid_id"):
        val = getattr(slots, key, None)
        if val:
            scope[key] = str(val)
    return scope


def _inline_sql_params(sql: str, params: dict[str, Any]) -> str:
    rendered = sql
    for key in sorted(params.keys(), key=len, reverse=True):
        val = params[key]
        lit = f"'{val}'" if isinstance(val, str) else str(val)
        rendered = re.sub(rf":{re.escape(key)}\b", lit, rendered)
    return rendered


def build_multi_day_history_sql(
    scope: dict[str, str],
    window: dict[str, Any],
    days: int,
    details: bool,
    metric: str = "charge_load_kw",
) -> tuple[dict[str, Any], _HistoryMetricSpec]:
    """Build parameterized multi-day same-slot SQL on `dws_panel` for ANY supported metric."""
    spec = _HISTORY_METRICS.get(metric) or _HISTORY_METRICS["charge_load_kw"]
    anchor_date = str(window["date"])[:10]
    anchor_slot = window.get("slot")
    start_date = (date.fromisoformat(anchor_date) - timedelta(days=days)).isoformat()

    params: dict[str, Any] = {
        "start_date": start_date,
        "end_date": anchor_date,
    }
    where_clauses = ["p.`date` BETWEEN :start_date AND :end_date"]

    if anchor_slot is not None:
        where_clauses.append("p.slot = :slot")
        params["slot"] = int(anchor_slot)
        select_head = "p.`date`, p.slot"
        group_tail = " GROUP BY p.`date`, p.slot" if not details else ""
        order_tail = " ORDER BY p.`date`" + (", p.grid_id" if details else "")
    else:
        select_head = "p.`date`"
        group_tail = " GROUP BY p.`date`" if not details else " GROUP BY p.`date`, p.grid_id"
        order_tail = " ORDER BY p.`date`" + (", p.grid_id" if details else "")

    for key in ("district", "street", "grid_id"):
        if scope.get(key):
            where_clauses.append(f"g.{key} = :{key}")
            params[key] = scope[key]

    if details and anchor_slot is not None:
        columns = spec.detail_select
    else:
        columns = (
            f"{spec.summary_expr}, "
            f"SUM(CASE WHEN {spec.valid_expr} THEN 1 ELSE 0 END) AS observed_count, "
            "COUNT(DISTINCT p.grid_id) AS grid_count, "
            "COUNT(*) AS record_count"
        )
        if details and anchor_slot is None:
            columns = f"p.grid_id, {spec.summary_expr}, SUM(CASE WHEN {spec.valid_expr} THEN 1 ELSE 0 END) AS observed_count"

    sql = (
        f"SELECT {select_head}, {columns} "
        "FROM dws_panel AS p "
        "JOIN dim_grid AS g ON p.grid_id = g.grid_id "
        f"WHERE {' AND '.join(where_clauses)}"
        f"{group_tail}{order_tail} LIMIT 500"
    )
    return (
        {
            "sql": sql,
            "params": params,
            "limit": 500,
            "method": "template",
        },
        spec,
    )


def _pick_sql_engine(
    question: str,
    source_hint: str,
    extra: dict[str, Any],
    tools: dict[str, BaseAgentTool],
    *,
    prefer_hive: bool = False,
) -> tuple[str, str]:
    """Return `(execution_engine, expected_source)` honoring explicit `require_hive` without silent downgrade."""
    require_hive = bool(extra.get("require_hive") or ("hive" in question.casefold()))
    if require_hive:
        return "hive", "hive"
    if source_hint == "hive" or prefer_hive:
        hive_tool = tools.get("hive_query")
        if hive_tool is not None and hive_tool.source_status("hive") in ("ready", "mock"):
            return "hive", "hive"
        return "mysql", "mysql"
    return "mysql", "mysql"


def _build_model_sql_system_prompt(table_metas: list[Any]) -> str:
    schema_lines: list[str] = []
    for meta in table_metas:
        entry = TABLE_CATALOG.get(meta.name)
        cols = sorted(entry.columns) if entry else list(meta.key_columns)
        schema_lines.append(
            f"- {meta.name} ({meta.chinese_label}): columns={cols}; "
            f"keys={list(meta.key_columns)}; notes={meta.metric_notes}"
        )
    return (
        "You generate ONE read-only MySQL SELECT query over the following authorized cpw_app tables ONLY.\n"
        "Rules:\n"
        "1. SELECT only, no comments, no SELECT * (except COUNT(*)), no dangerous functions, explicit JOIN ON, LIMIT <= 500.\n"
        "2. Data dates are 2026-09-01 to 2026-09-07; slot is 1..96 (18:00=73).\n"
        "3. For static dimension tables (dim_pile_info, dim_station_info, dim_grid, dim_grid_pile_profile), do NOT filter by date; "
        "when grouping by build_year, filter WHERE build_year IS NOT NULL AND build_year > 0.\n"
        "4. Preserve every confirmed district/street/grid_id/slot/date filter from slots. "
        "For single-district rankings without an explicit entity, group by street in ads_street_daily with WHERE district = '...'. "
        "For date-grouped questions ('哪天'/'每天'), project/group by date without forcing a single-day filter.\n"
        "5. Never fabricate numbers. Return ONLY JSON: {\"sql\": \"...\", \"explanation\": \"...\"}.\n"
        "Authorized tables:\n" + "\n".join(schema_lines)
    )


def _clean_slots_for_sql_bind(slots_dict: dict[str, Any]) -> dict[str, Any]:
    return {
        k: v
        for k, v in slots_dict.items()
        if v is not None
        and v != []
        and k in ("district", "street", "grid_id", "data_date", "slot", "top_n", "metric", "threshold", "op", "compare_districts")
    }


def _semantic_from_compiled(spec: QuerySpec, compiled: Any, *, certified: bool = True) -> dict[str, Any]:
    metrics_list = []
    for mkey in spec.metrics:
        mdef = get_metric(mkey)
        if mdef:
            metrics_list.append(
                {"key": mdef.key, "label": mdef.label, "formula": mdef.formula, "unit": mdef.unit}
            )
    filters = {f.field: f.value for f in spec.filters}
    if spec.date:
        filters["date"] = spec.date
    if spec.slot is not None:
        filters["slot"] = spec.slot
    return {
        "metrics": metrics_list,
        "filters": filters,
        "grain": compiled.grain,
        "tables": list(compiled.tables),
        "playbook": None,
        "certified": certified,
    }


async def select_strategy_node(state: QueryState, config: RunnableConfig) -> dict[str, Any]:
    """Node 1: Select execution strategy & prepare controlled tool/semantic/model_sql inputs."""
    t0 = time.perf_counter()
    configurable = (config or {}).get("configurable") or {}
    tools = _resolve_tools(configurable)
    settings = _resolve_settings(configurable)
    llm_client = _resolve_llm_client(configurable, settings)

    task: QueryTaskInput = _as_dict(state.get("task"))
    task_id = str(task.get("task_id") or "query")
    question = str(task.get("question") or "").strip()
    q_low = question.casefold()
    source_hint = str(task.get("source_hint") or "auto").strip().lower()
    window_ref = _as_dict(task.get("window_ref"))
    extra = _as_dict(task.get("extra_params"))
    explicit_goal = str(task.get("goal") or extra.get("goal") or "").strip().lower()
    steps = list(state.get("steps") or [])

    raw_slots = extract_slots(question)
    slots = _merge_slots_with_extra(raw_slots, extra)
    if (
        "负荷" in question
        and any(k in question for k in ("全天", "一天", "24小时", "96时段", "变化", "趋势", "走势", "曲线", "波动"))
        and slots.slot is None
        and not slots.slot_window
    ):
        slots = ExtractedSlots(
            district=slots.district,
            street=slots.street,
            metric="charge_load_kw",
            slot=slots.slot,
            data_date=slots.data_date,
            threshold=slots.threshold,
            top_n=slots.top_n,
            grid_id=slots.grid_id,
            compare_districts=list(slots.compare_districts),
            date_out_of_range=slots.date_out_of_range,
            slot_window=slots.slot_window,
            time_explicit=True,
            metric_ambiguous=False,
            street_candidates=list(slots.street_candidates),
            count_of=slots.count_of,
            op=slots.op,
        )
    slots_dict = _slots_to_dict(slots)
    scope = _extract_scope(slots, extra)

    metric = _normalize_metric_key(slots.metric) or _normalize_metric_key(extra.get("metric")) or ""
    unit = _UNIT_BY_METRIC.get(metric, "")

    def _finish_error(
        err: str,
        *,
        code: str,
        out_of_range: bool = False,
        expected_source: str = "mysql",
        tool_name: str = "hive_query",
        window: dict[str, Any] | None = None,
        goal: str = "",
    ) -> dict[str, Any]:
        step = emit_step(
            "select_strategy",
            "skipped" if out_of_range else "failed",
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            title="查询策略选择",
            detail=err,
            task_id=task_id,
            role="query",
            tags=["安全/范围拦截"],
        )
        return {
            "strategy": "fallback",
            "tool_name": tool_name,
            "params": {},
            "sql": None,
            "display_sql": None,
            "rows": [],
            "repair_attempts": 0,
            "error": err,
            "error_code": code,
            "out_of_range": out_of_range,
            "goal": goal or explicit_goal,
            "slots": slots_dict,
            "scope": scope,
            "window": window or {},
            "metric": metric,
            "unit": unit,
            "expected_source": expected_source,
            "actual_source": "未执行",
            "certified": False,
            "semantic_summary": {},
            "steps": upsert_step(steps, step),
        }

    # 1. Upfront safety, scope & date-range guards
    if not question and not explicit_goal:
        return _finish_error("查询子任务缺少问题描述。", code="INVALID_TASK")

    if _FORBIDDEN_OBJECT_RE.search(question):
        return _finish_error(
            "安全边界限制：仅允许对 18 张授权数据表进行只读分析查询，已拒绝访问系统表或危险操作。",
            code="FORBIDDEN_QUERY",
        )

    if slots.date_out_of_range:
        return _finish_error(
            f"数据范围边界：请求日期 {slots.date_out_of_range} 超出系统覆盖范围（仅支持 {VALID_DATE_MIN} 至 {VALID_DATE_MAX}）。",
            code="OUT_OF_RANGE",
            out_of_range=True,
        )

    if scope.get("street") and scope.get("district"):
        canonical_dist = STATIC_STREET_TO_DISTRICT.get(scope["street"])
        if canonical_dist and canonical_dist != scope["district"]:
            return _finish_error("街道与行政区不匹配，请核实查询地区。", code="SCOPE_MISMATCH")

    # 1b. Certified diagnostic sub-queries for Analysis Sub-Agent (`fault_missing`, `supply_gap`)
    if explicit_goal in (
        "fault_actual",
        "fault_baseline",
        "fault_slots",
        "fault_districts",
        "quality_summary",
        "slot_missing",
        "district_missing",
        "dual_capacity",
        "gap_top",
        "gap_districts",
        "gap_idle",
    ):
        diag = _build_diagnostic_query(explicit_goal, scope, extra, slots, tools, question, source_hint)
        if diag is not None:
            step = emit_step(
                "select_strategy",
                "ok",
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                title="查询策略选择",
                detail=f"受控诊断模板（{explicit_goal}）",
                task_id=task_id,
                role="query",
                tags=["受控诊断模板", explicit_goal],
            )
            diag["slots"] = slots_dict
            diag["scope"] = scope
            diag["steps"] = upsert_step(steps, step)
            return diag

    # 2. Controlled Multi-day Same-Slot Historical Summary / Grid Details
    is_history_details = bool(extra.get("details_only") or explicit_goal == "details")
    is_multi_day_history = (
        explicit_goal in ("history", "details")
        or is_history_details
        or (
            extra.get("days") is not None
            and (bool(window_ref) or source_hint == "hive" or slots.slot is not None or extra.get("slot") is not None)
        )
    )
    if is_multi_day_history:
        days = _safe_int(extra.get("days"), 5)
        if days is None:
            days = 5
        if not 1 <= days <= 6:
            return _finish_error(
                f"历史同期仅支持前 1 至 6 天，请求的 {days} 天超出支持范围。",
                code="OUT_OF_RANGE",
                out_of_range=True,
                expected_source="hive",
            )
        anchor_date = str(window_ref.get("date") or extra.get("date") or slots.data_date or VALID_DATE_MAX)[:10]
        anchor_slot = (
            _safe_slot_int(window_ref.get("slot"))
            if window_ref.get("slot") is not None
            else _safe_slot_int(extra.get("slot"), slots.slot)
        )
        eff_metric = metric or "charge_load_kw"
        win: dict[str, Any] = dict(window_ref)
        win["date"] = anchor_date
        if anchor_slot is not None:
            win["slot"] = int(anchor_slot)
        sql_params, mspec = build_multi_day_history_sql(scope, win, days, is_history_details, eff_metric)
        start_date = sql_params["params"]["start_date"]
        engine, expected_source = _pick_sql_engine(question, source_hint, extra, tools, prefer_hive=True)
        sql_params["engine"] = engine
        goal = "details" if is_history_details else "history"

        if start_date < VALID_DATE_MIN or anchor_date > VALID_DATE_MAX:
            return _finish_error(
                f"历史同期需要 {start_date} 起的数据，超出系统历史覆盖范围（{VALID_DATE_MIN} 至 {VALID_DATE_MAX}）。",
                code="OUT_OF_RANGE",
                out_of_range=True,
                expected_source=expected_source,
                window=win,
                goal=goal,
            )

        display_sql = _inline_sql_params(sql_params["sql"], sql_params["params"])
        step = emit_step(
            "select_strategy",
            "ok",
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            title="查询策略选择",
            detail=f"受控历史同期模板（{'网格明细' if is_history_details else '日汇总'} · {mspec.label} · 前 {days} 天）",
            task_id=task_id,
            role="query",
            tags=["受控窗口查询", f"引擎: {engine}", "⊞ dws_panel"],
        )
        return {
            "strategy": "tool_lookup",
            "tool_name": "hive_query",
            "params": sql_params,
            "sql": sql_params["sql"],
            "display_sql": display_sql,
            "repair_attempts": 0,
            "error": "",
            "error_code": "",
            "out_of_range": False,
            "goal": goal,
            "slots": slots_dict,
            "scope": scope,
            "window": win,
            "metric": mspec.key,
            "unit": mspec.unit,
            "expected_source": expected_source,
            "certified": True,
            "semantic_summary": {
                "metrics": [{"key": mspec.key, "label": mspec.label, "formula": mspec.formula, "unit": mspec.unit}],
                "filters": {**scope, "date_range": [start_date, anchor_date], **({"slot": int(anchor_slot)} if anchor_slot is not None else {})},
                "grain": "grid_slot" if is_history_details else "date_slot",
                "tables": ["dws_panel", "dim_grid"],
                "playbook": None,
                "certified": True,
            },
            "steps": upsert_step(steps, step),
        }

    # 3. Controlled Forecast Lookup (`published` / `alerts` / `series` / `overview` / `rules` / `grid`)
    asks_forecast = (
        source_hint == "forecast"
        or explicit_goal == "forecast"
        or (source_hint == "auto" and any(k in q_low for k in _FORECAST_CUES))
    )
    if asks_forecast:
        fc_query = str(extra.get("query") or "").strip().lower()
        if not fc_query:
            if explicit_goal == "forecast" or bool(window_ref) or any(
                k in question for k in ("下一时段", "下个时段", "已发布", "过载风险", "排队风险", "未来四窗", "未来4")
            ):
                fc_query = "published"
            elif any(k in question for k in ("规则", "阈值")) and not any(k in question for k in ("风险", "预警")):
                fc_query = "rules"
            elif any(k in q_low for k in ("wape", "mae", "rmse", "评估", "误差指标", "准确率")):
                fc_query = "overview"
            elif any(k in question for k in ("曲线", "误差带", "回测", "实测", "对比")):
                fc_query = "series"
            elif any(k in question for k in ("风险", "预警", "告警", "过载", "排队")):
                fc_query = "alerts"
            elif scope.get("grid_id") and slots.slot is not None:
                fc_query = "grid"
            else:
                fc_query = "series"

        default_horizon = 4 if re.search(r"未来\s*(?:四|4)|一小时|1小时", question) else 1
        horizon = max(1, min(4, _safe_int(extra.get("horizon"), default_horizon) or default_horizon))
        if fc_query == "published":
            origin_slot = _safe_slot_int(window_ref.get("slot"))
            if window_ref.get("date") and origin_slot is not None:
                origin_date = str(window_ref["date"])[:10]
                valid, outside = compute_next_windows(origin_date, origin_slot, horizon)
                dates = valid + outside
                day, first_slot = dates[0]
                fc_window: dict[str, Any] = {
                    "date": day,
                    "slot": first_slot,
                    "target_date": day,
                    "target_slots": [s for _, s in dates],
                    "horizon": horizon,
                    "origin_date": origin_date,
                    "origin_slot": origin_slot,
                }
                if window_ref.get("window_end"):
                    fc_window["issued_before"] = window_ref["window_end"]
            else:
                day = str(extra.get("date") or slots.data_date or VALID_DATE_MAX)[:10]
                first_slot = _safe_slot_int(extra.get("from_slot")) or _safe_slot_int(extra.get("slot")) or slots.slot or 73
                valid, outside = compute_next_windows(day, first_slot - 1, horizon) if first_slot > 1 else (
                    [(day, s) for s in range(1, min(97, 1 + horizon))], []
                )
                dates = valid + outside
                fc_window = {
                    "date": day,
                    "slot": first_slot,
                    "target_date": day,
                    "target_slots": [s for _, s in dates],
                    "horizon": horizon,
                }
                if extra.get("issued_before"):
                    fc_window["issued_before"] = extra["issued_before"]

            if day != VALID_DATE_MAX or outside or len({d for d, _ in valid}) > 1:
                bad_d, bad_s = (outside or dates)[0]
                return _finish_error(
                    f"目标时段 {bad_d} 第 {bad_s} 段超出本批次预测覆盖范围（仅支持 {VALID_DATE_MAX} 第 1 至 96 段）。",
                    code="OUT_OF_RANGE",
                    out_of_range=True,
                    expected_source="forecast",
                    tool_name="forecast_lookup",
                    window=fc_window,
                    goal="forecast",
                )

            fc_params: dict[str, Any] = {
                "query": "published",
                **scope,
                "date": day,
                "from_slot": first_slot,
                "horizon": horizon,
            }
            if fc_window.get("issued_before"):
                fc_params["issued_before"] = fc_window["issued_before"]
            goal = "forecast"
        else:
            day = str(extra.get("date") or slots.data_date or VALID_DATE_MAX)[:10]
            fc_params = {"query": fc_query, **scope, "date": day}
            if fc_query == "alerts":
                first_slot = _safe_slot_int(extra.get("from_slot")) or _safe_slot_int(extra.get("slot")) or slots.slot or 73
                fc_params["from_slot"] = first_slot
                fc_params["horizon"] = horizon
            elif fc_query in ("grid", "series"):
                eff_slot = _safe_slot_int(extra.get("slot"), slots.slot)
                if eff_slot is not None:
                    fc_params["slot"] = eff_slot

            first = _safe_int(fc_params.get("from_slot") or fc_params.get("slot"), 1) or 1
            last = first + (_safe_int(fc_params.get("horizon"), 1) or 1) - 1
            fc_window = {
                "date": day,
                "slot": fc_params.get("slot") or fc_params.get("from_slot"),
                "target_date": day,
                "target_slots": list(range(first, last + 1)) if fc_query in ("alerts", "grid") else [],
            }
            if fc_query != "rules" and (day != VALID_DATE_MAX or not 1 <= first <= last <= 96):
                return _finish_error(
                    f"预测发布范围为 {VALID_DATE_MAX} 第 1 至 96 段，请选择范围内的时段。",
                    code="OUT_OF_RANGE",
                    out_of_range=True,
                    expected_source="forecast",
                    tool_name="forecast_lookup",
                    window=fc_window,
                    goal=f"forecast_{fc_query}",
                )
            goal = f"forecast_{fc_query}"

        eff_metric = metric or "charge_load_kw"
        eff_unit = _UNIT_BY_METRIC.get(eff_metric, "kW")
        step = emit_step(
            "select_strategy",
            "ok",
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            title="查询策略选择",
            detail=f"受控预测工具 forecast_lookup ({fc_query})",
            task_id=task_id,
            role="query",
            tags=["受控预测接口", f"query={fc_query}", "⊞ ads_forecast"],
        )
        return {
            "strategy": "tool_lookup",
            "tool_name": "forecast_lookup",
            "params": fc_params,
            "sql": None,
            "display_sql": None,
            "repair_attempts": 0,
            "error": "",
            "error_code": "",
            "out_of_range": False,
            "goal": goal,
            "slots": slots_dict,
            "scope": scope,
            "window": fc_window,
            "metric": eff_metric,
            "unit": eff_unit,
            "expected_source": "forecast",
            "certified": True,
            "semantic_summary": {
                "metrics": [
                    {"key": "predicted_charge_load_kw", "label": "预测充电负荷", "formula": "published forecast", "unit": "kW"},
                    {"key": "predicted_charging_veh_count", "label": "预测充电车数", "formula": "published forecast", "unit": "辆"},
                ],
                "filters": {**scope, "date": fc_window.get("date")},
                "grain": "grid_slot" if fc_query in ("published", "alerts", "grid") else "slot",
                "tables": ["ads_forecast"],
                "playbook": None,
                "certified": True,
            },
            "steps": upsert_step(steps, step),
        }

    # 4. Controlled Realtime Stats (`completed` / `overview` / `alerts` / `rules` / `timeseries`)
    asks_realtime = (
        source_hint == "realtime"
        or explicit_goal == "latest"
        or (
            source_hint == "auto"
            and "hbase" not in q_low
            and "hive" not in q_low
            and (any(k in question for k in _REALTIME_CUES) or any(k in question for k in _COMPLETED_WINDOW_CUES))
        )
    )
    if asks_realtime:
        rt_query = str(extra.get("query") or "").strip().lower()
        if not rt_query:
            if explicit_goal == "latest" or any(k in question for k in _COMPLETED_WINDOW_CUES):
                rt_query = "completed"
            elif "告警" in question:
                rt_query = "alerts"
            elif "规则" in question:
                rt_query = "rules"
            elif "趋势" in question or "曲线" in question:
                rt_query = "timeseries"
            else:
                rt_query = "completed" if source_hint == "realtime" and slots.slot is None else "overview"

        rt_params: dict[str, Any] = {"query": rt_query, **scope}
        req_date = extra.get("date") or slots.data_date
        req_slot = _safe_slot_int(extra.get("slot"), slots.slot)
        if rt_query != "rules":
            if req_date and not isinstance(req_date, (dict, list, bool)):
                rt_params["date"] = str(req_date)[:10]
            elif rt_query != "completed":
                rt_params["date"] = VALID_DATE_MAX
            if req_slot is not None and rt_query != "completed":
                rt_params["slot"] = req_slot

        rt_window: dict[str, Any] = {}
        if req_date and not isinstance(req_date, (dict, list, bool)):
            rt_window["requested_date"] = str(req_date)[:10]
        if req_slot is not None:
            rt_window["requested_slot"] = req_slot

        eff_metric = metric or "charge_load_kw"
        eff_unit = _UNIT_BY_METRIC.get(eff_metric, "kW")
        goal = "latest" if rt_query == "completed" else f"realtime_{rt_query}"
        step = emit_step(
            "select_strategy",
            "ok",
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            title="查询策略选择",
            detail=f"受控实时监控工具 realtime_stats ({rt_query})",
            task_id=task_id,
            role="query",
            tags=["受控实时接口", f"query={rt_query}", "⊞ rt_grid_15min"],
        )
        return {
            "strategy": "tool_lookup",
            "tool_name": "realtime_stats",
            "params": rt_params,
            "sql": None,
            "display_sql": None,
            "repair_attempts": 0,
            "error": "",
            "error_code": "",
            "out_of_range": False,
            "goal": goal,
            "slots": slots_dict,
            "scope": scope,
            "window": rt_window,
            "metric": eff_metric,
            "unit": eff_unit,
            "expected_source": "realtime",
            "certified": True,
            "semantic_summary": {
                "metrics": [{"key": eff_metric, "label": (get_metric(eff_metric).label if get_metric(eff_metric) else eff_metric), "unit": eff_unit}],
                "filters": {**scope, **({"date": rt_params["date"]} if rt_params.get("date") else {})},
                "grain": "window",
                "tables": ["rt_alert" if rt_query == "alerts" else ("rt_rule_config" if rt_query == "rules" else "rt_grid_15min")],
                "playbook": None,
                "certified": True,
            },
            "steps": upsert_step(steps, step),
        }

    # 5. Controlled HBase Point Lookup (`street_15min` / `street_daily` / `grid_latest`)
    has_hbase_cue = any(k in q_low for k in _HBASE_CURVE_CUES)
    is_grid_snapshot = (
        explicit_goal == "grid_latest"
        or extra.get("lookup_type") == "grid_latest"
        or (
            bool(scope.get("grid_id"))
            and "hive" not in q_low
            and slots.slot is None
            and any(k in q_low for k in ("最新", "快照", "点查", "hbase", "详情"))
        )
    )
    is_street_lookup = (
        explicit_goal in ("curve", "street_daily")
        or extra.get("lookup_type") in ("street_15min", "street_daily")
        or (
            bool(scope.get("street") and scope.get("district"))
            and "hive" not in q_low
            and slots.slot is None
            and (source_hint == "hbase" or has_hbase_cue)
        )
    )
    if source_hint == "hbase" and not (is_grid_snapshot or is_street_lookup):
        return _finish_error(
            "HBase 仅支持街道 96 段曲线、街道日汇总和网格最新快照，请补充街道或网格编号。",
            code="MISSING_SCOPE",
            expected_source="hbase",
            tool_name="hbase_lookup",
        )

    if is_grid_snapshot or is_street_lookup:
        require_hbase = bool(extra.get("require_hbase") or ("hbase" in q_low))
        target_date = str(extra.get("date") or slots.data_date or VALID_DATE_MAX)[:10]
        if is_grid_snapshot:
            if target_date != VALID_DATE_MAX:
                return _finish_error(
                    "网格点查仅提供最新快照，不能代替指定日期的历史记录。",
                    code="OUT_OF_RANGE",
                    out_of_range=True,
                    expected_source="hbase",
                    tool_name="hbase_lookup",
                    window={"date": target_date},
                    goal="grid_latest",
                )
            ltype = "grid_latest"
            hb_params: dict[str, Any] = {
                "lookup_type": "grid_latest",
                "grid_id": scope["grid_id"],
                "require_hbase": require_hbase,
            }
            if scope.get("district"):
                hb_params["district"] = scope["district"]
            if scope.get("street"):
                hb_params["street"] = scope["street"]
            hb_window = {"date": target_date}
            eff_metric = metric or "avg_charge_load_kw"
            goal = "grid_latest"
        else:
            ltype = str(
                extra.get("lookup_type")
                or ("street_daily" if (explicit_goal == "street_daily" or "日汇总" in question or ("电量" in question and "曲线" not in question)) else "street_15min")
            )
            hb_params = {
                "lookup_type": ltype,
                "district": scope["district"],
                "street": scope["street"],
                "date": target_date,
                "require_hbase": require_hbase,
            }
            hb_window = {"date": target_date}
            eff_metric = "energy_kwh" if ltype == "street_daily" else (metric or "charge_load_kw")
            goal = "curve" if ltype == "street_15min" else "street_daily"

        eff_unit = _UNIT_BY_METRIC.get(eff_metric, "kW")
        step = emit_step(
            "select_strategy",
            "ok",
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            title="查询策略选择",
            detail=f"受控点查工具 hbase_lookup ({ltype}, require_hbase={require_hbase})",
            task_id=task_id,
            role="query",
            tags=["HBase 点查", ltype],
        )
        return {
            "strategy": "tool_lookup",
            "tool_name": "hbase_lookup",
            "params": hb_params,
            "sql": None,
            "display_sql": None,
            "repair_attempts": 0,
            "error": "",
            "error_code": "",
            "out_of_range": False,
            "goal": goal,
            "slots": slots_dict,
            "scope": scope,
            "window": hb_window,
            "metric": eff_metric,
            "unit": eff_unit,
            "expected_source": "hbase",
            "certified": True,
            "semantic_summary": {
                "metrics": [{"key": eff_metric, "label": (get_metric(eff_metric).label if get_metric(eff_metric) else eff_metric), "unit": eff_unit}],
                "filters": {**scope, "date": target_date},
                "grain": "slot" if ltype == "street_15min" else ("grid" if ltype == "grid_latest" else "street"),
                "tables": ["ads_grid_heatmap" if ltype == "grid_latest" else ("ads_street_daily" if ltype == "street_daily" else "dws_panel")],
                "playbook": None,
                "certified": True,
            },
            "steps": upsert_step(steps, step),
        }

    # 6. Semantic DSL certified fast-path (`parse_rule_based` / `parse_to_queryspec` -> `compile_queryspec`)
    engine, expected_source = _pick_sql_engine(question, source_hint, extra, tools, prefer_hive=False)
    default_date = slots.data_date or VALID_DATE_MAX
    wants_open_sql = any(cue in q_low for cue in _OPEN_SQL_CUES)
    fallback_spec_dump: dict[str, Any] | None = None

    if not wants_open_sql:
        locked_street_keys = extra.get("street_keys")
        if isinstance(locked_street_keys, list) and locked_street_keys:
            clean_keys = [
                (str(pair[0]), str(pair[1]))
                for pair in locked_street_keys
                if isinstance(pair, (list, tuple)) and len(pair) == 2 and pair[0] and pair[1]
            ]
            if clean_keys:
                lock_metric = metric or "energy_kwh"
                lock_spec = QuerySpec(
                    intent="aggregate",
                    metrics=[lock_metric],
                    group_by=["district", "street"],
                    street_keys=clean_keys,
                    date=slots.data_date or default_date,
                    slot=slots.slot,
                    limit=max(len(clean_keys), 10),
                )
                try:
                    compiled = compile_queryspec(lock_spec, default_date=default_date)
                    eff_unit = compiled.unit or _UNIT_BY_METRIC.get(lock_metric, "")
                    step = emit_step(
                        "select_strategy",
                        "ok",
                        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                        title="查询策略选择",
                        detail=f"受控语义快路径编译（锁定 {len(clean_keys)} 个街道）：{', '.join(compiled.tables)}",
                        task_id=task_id,
                        role="query",
                        tags=["受控语义层", "实体锁定", *(f"⊞ {t}" for t in compiled.tables)],
                    )
                    return {
                        "strategy": "semantic",
                        "tool_name": "hive_query",
                        "params": {
                            "sql": compiled.sql,
                            "params": compiled.params,
                            "limit": 500,
                            "engine": engine,
                            "method": "semantic",
                        },
                        "sql": compiled.sql,
                        "display_sql": compiled.display_sql,
                        "repair_attempts": 0,
                        "error": "",
                        "error_code": "",
                        "out_of_range": False,
                        "goal": "locked_streets",
                        "slots": slots_dict,
                        "scope": scope,
                        "window": {k: v for k, v in (("date", lock_spec.date), ("slot", lock_spec.slot)) if v is not None},
                        "metric": lock_metric,
                        "unit": eff_unit,
                        "expected_source": expected_source,
                        "certified": True,
                        "semantic_summary": _semantic_from_compiled(lock_spec, compiled, certified=True),
                        "steps": upsert_step(steps, step),
                    }
                except (KeyError, ValueError):
                    pass

        rule_spec, confidence = parse_rule_based(question, slots, default_date=default_date)
        if rule_spec is not None and confidence >= 0.7:
            try:
                compiled = compile_queryspec(rule_spec, default_date=default_date)
                lead_metric = rule_spec.metrics[0] if rule_spec.metrics else (metric or "")
                eff_unit = compiled.unit or _UNIT_BY_METRIC.get(lead_metric, "")
                sem_window: dict[str, Any] = {}
                if rule_spec.date:
                    sem_window["date"] = rule_spec.date
                if rule_spec.slot is not None:
                    sem_window["slot"] = rule_spec.slot
                step = emit_step(
                    "select_strategy",
                    "ok",
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                    title="查询策略选择",
                    detail=f"受控语义快路径编译：{', '.join(compiled.tables)}（置信度 {confidence:.2f}）",
                    task_id=task_id,
                    role="query",
                    tags=["受控语义层", *(f"⊞ {t}" for t in compiled.tables)],
                )
                return {
                    "strategy": "semantic",
                    "tool_name": "hive_query",
                    "params": {
                        "sql": compiled.sql,
                        "params": compiled.params,
                        "limit": 500,
                        "engine": engine,
                        "method": "semantic",
                    },
                    "sql": compiled.sql,
                    "display_sql": compiled.display_sql,
                    "repair_attempts": 0,
                    "error": "",
                    "error_code": "",
                    "out_of_range": False,
                    "goal": rule_spec.intent,
                    "slots": slots_dict,
                    "scope": scope,
                    "window": sem_window,
                    "metric": lead_metric,
                    "unit": eff_unit,
                    "expected_source": expected_source,
                    "certified": True,
                    "semantic_summary": _semantic_from_compiled(rule_spec, compiled, certified=True),
                    "steps": upsert_step(steps, step),
                }
            except (KeyError, ValueError):
                pass
        elif rule_spec is not None:
            # Preserve validated low-confidence rule spec as offline fallback (e.g. typo preserving district)
            try:
                compile_queryspec(rule_spec, default_date=default_date)
                fallback_spec_dump = rule_spec.model_dump()
            except (KeyError, ValueError):
                fallback_spec_dump = None

        # Low-confidence rule or no rule match: give LLM semantic QuerySpec a chance first when configured
        if llm_client.is_configured:
            parse_res = await parse_to_queryspec(
                question,
                slots,
                llm_client=llm_client,
                default_date=default_date,
            )
            if parse_res.strategy == "llm" and parse_res.spec is not None:
                try:
                    compiled = compile_queryspec(parse_res.spec, default_date=default_date)
                    lead_metric = parse_res.spec.metrics[0] if parse_res.spec.metrics else (metric or "")
                    eff_unit = compiled.unit or _UNIT_BY_METRIC.get(lead_metric, "")
                    sem_window = {}
                    if parse_res.spec.date:
                        sem_window["date"] = parse_res.spec.date
                    if parse_res.spec.slot is not None:
                        sem_window["slot"] = parse_res.spec.slot
                    step = emit_step(
                        "select_strategy",
                        "ok",
                        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                        title="查询策略选择",
                        detail=f"语义模型解析并编译：{', '.join(compiled.tables)}",
                        task_id=task_id,
                        role="query",
                        tags=["受控语义层", "LLM 纠偏", *(f"⊞ {t}" for t in compiled.tables)],
                    )
                    return {
                        "strategy": "semantic",
                        "tool_name": "hive_query",
                        "params": {
                            "sql": compiled.sql,
                            "params": compiled.params,
                            "limit": 500,
                            "engine": engine,
                            "method": "semantic",
                        },
                        "sql": compiled.sql,
                        "display_sql": compiled.display_sql,
                        "repair_attempts": 0,
                        "error": "",
                        "error_code": "",
                        "out_of_range": False,
                        "goal": parse_res.spec.intent,
                        "slots": slots_dict,
                        "scope": scope,
                        "window": sem_window,
                        "metric": lead_metric,
                        "unit": eff_unit,
                        "expected_source": expected_source,
                        "certified": True,
                        "semantic_summary": _semantic_from_compiled(parse_res.spec, compiled, certified=True),
                        "steps": upsert_step(steps, step),
                    }
                except (KeyError, ValueError):
                    pass

    # 7. Controlled model_sql fallback (retrieve 4-6 relevant tables from semantic/catalog.py)
    table_metas = retrieve_relevant_tables(question, top_k=6)
    candidate_tables = [m.name for m in table_metas]
    if llm_client.is_configured:
        step = emit_step(
            "select_strategy",
            "ok",
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            title="查询策略选择",
            detail=f"转入受控 NL2SQL，检索相关表：{', '.join(candidate_tables)}",
            task_id=task_id,
            role="query",
            tags=["受控 NL2SQL", *(f"⊞ {t}" for t in candidate_tables[:3])],
        )
        return {
            "strategy": "model_sql",
            "tool_name": "hive_query",
            "params": {"engine": engine, "limit": min(500, max(1, int(settings.nl2sql_max_rows)))},
            "sql": None,
            "display_sql": None,
            "repair_attempts": 0,
            "error": "",
            "error_code": "",
            "out_of_range": False,
            "goal": explicit_goal or "explore",
            "slots": slots_dict,
            "scope": scope,
            "window": {k: v for k, v in (("date", slots.data_date), ("slot", slots.slot)) if v is not None},
            "metric": metric,
            "unit": unit,
            "expected_source": expected_source,
            "certified": False,
            "candidate_tables": candidate_tables,
            "fallback_spec": fallback_spec_dump,
            "semantic_summary": {
                "metrics": [{"key": metric, "label": get_metric(metric).label, "unit": unit}] if metric and get_metric(metric) else [],
                "filters": {k: v for k, v in slots_dict.items() if v is not None and k in ("district", "street", "grid_id", "data_date", "slot")},
                "grain": "custom",
                "tables": candidate_tables,
                "playbook": None,
                "certified": False,
            },
            "steps": upsert_step(steps, step),
        }

    # 8. Offline degradation: if low-confidence rule_spec compiled safely, run it honestly as fallback
    if fallback_spec_dump is not None:
        fb_spec = QuerySpec.model_validate(fallback_spec_dump)
        compiled = compile_queryspec(fb_spec, default_date=default_date)
        lead_metric = fb_spec.metrics[0] if fb_spec.metrics else (metric or "")
        eff_unit = compiled.unit or _UNIT_BY_METRIC.get(lead_metric, "")
        step = emit_step(
            "select_strategy",
            "ok",
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            title="查询策略选择",
            detail=f"{FALLBACK_NOTICE}，按保守规则编译 {', '.join(compiled.tables)}",
            task_id=task_id,
            role="query",
            tags=["规则降级", *(f"⊞ {t}" for t in compiled.tables)],
        )
        return {
            "strategy": "fallback",
            "tool_name": "hive_query",
            "params": {
                "sql": compiled.sql,
                "params": compiled.params,
                "limit": 500,
                "engine": engine,
                "method": "semantic",
            },
            "sql": compiled.sql,
            "display_sql": compiled.display_sql,
            "repair_attempts": 0,
            "error": "",
            "error_code": "",
            "out_of_range": False,
            "goal": fb_spec.intent,
            "slots": slots_dict,
            "scope": scope,
            "window": {k: v for k, v in (("date", fb_spec.date), ("slot", fb_spec.slot)) if v is not None},
            "metric": lead_metric,
            "unit": eff_unit,
            "expected_source": expected_source,
            "certified": False,
            "semantic_summary": _semantic_from_compiled(fb_spec, compiled, certified=False),
            "steps": upsert_step(steps, step),
        }

    return _finish_error(
        f"{FALLBACK_NOTICE}。当前问题超出受控模板范围，且未启用模型 SQL 生成。",
        code="LLM_UNAVAILABLE",
        expected_source=expected_source,
        tool_name="hive_query",
    )


async def _execute_tool_with_budget(
    tool_name: str,
    params: dict[str, Any],
    *,
    tools: dict[str, BaseAgentTool],
    configurable: dict[str, Any],
    summary: str,
) -> dict[str, Any]:
    remaining = _remaining_seconds(configurable, default_budget=10.0)
    if remaining <= 0:
        return {"rows": [], "status": "timeout", "error": f"{summary}超时。", "elapsed_ms": 0.0}

    eff_params = dict(params)
    if tool_name == "hive_query":
        eff_params["timeout_s"] = max(1, min(10, int(math.ceil(remaining))))

    started = time.perf_counter()
    try:
        async with asyncio.timeout(min(10.0, remaining)):
            result = await tools[tool_name].aexecute(eff_params)
    except TimeoutError:
        result = {"rows": [], "status": "timeout", "error": f"{summary}超时。"}
    except (ValueError, OSError, RuntimeError) as exc:
        result = {"rows": [], "status": "unavailable", "error": f"{summary}失败：{exc}"}

    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
    result.setdefault("elapsed_ms", elapsed_ms)

    ports = configurable.get("ports")
    engine = ENGINES.get(tool_name, "mysql")
    if getattr(ports, "mode", "") == "mock" or engine in getattr(ports, "sources", ()):
        result["mode"] = "mock"
        if result.get("status") not in ("ok", "empty"):
            result["source"] = "mock." + (eff_params.get("engine") or engine)
    return result


async def _generate_and_execute_model_sql(
    state: QueryState,
    configurable: dict[str, Any],
    *,
    is_repair: bool,
) -> dict[str, Any]:
    """Generate (or repair) model SQL -> 6-gate AST -> bind_generated_sql -> execute hive_query."""
    t0 = time.perf_counter()
    tools = _resolve_tools(configurable)
    settings = _resolve_settings(configurable)
    llm_client = _resolve_llm_client(configurable, settings)

    task = state.get("task") or {}
    task_id = str(task.get("task_id") or "query")
    question = str(task.get("question") or "").strip()
    steps = list(state.get("steps") or [])
    trace_list = list(state.get("trace") or [])
    slots_dict = dict(state.get("slots") or {})
    clean_slots = _clean_slots_for_sql_bind(slots_dict)

    table_metas = retrieve_relevant_tables(question, top_k=6)
    system_prompt = _build_model_sql_system_prompt(table_metas)
    max_rows = min(500, max(1, int((state.get("params") or {}).get("limit") or settings.nl2sql_max_rows)))
    engine = str((state.get("params") or {}).get("engine") or "mysql")

    user_payload = json.dumps(
        {
            "question": question,
            "slots": clean_slots,
            "candidate_tables": [m.name for m in table_metas],
        },
        ensure_ascii=False,
    )

    if is_repair:
        prev_sql = state.get("raw_sql") or state.get("display_sql") or ""
        prev_err = state.get("error") or "未通过校验或执行失败"
        prompt = (
            f"{user_payload}\n"
            f"上一次生成的 SQL：{prev_sql}\n"
            f"失败原因：{prev_err}\n"
            "请根据错误原因修正 SQL，严格遵守 18 张表及列白名单、显式 JOIN ON、只读 SELECT 与已确认范围条件，仅返回 JSON。"
        )
        purpose = "sql_repair"
    else:
        prompt = user_payload
        purpose = "sql"

    cap = await probe_json_mode(llm_client)
    if not cap.json_mode_supported:
        # Try offline fallback_spec if we saved one for a low-confidence rule match
        fb_dump = state.get("fallback_spec")
        if fb_dump and not is_repair:
            fb_spec = QuerySpec.model_validate(fb_dump)
            default_date = slots_dict.get("data_date") or VALID_DATE_MAX
            compiled = compile_queryspec(fb_spec, default_date=default_date)
            exec_params = {
                "sql": compiled.sql,
                "params": compiled.params,
                "limit": 500,
                "engine": engine,
                "method": "semantic",
            }
            res = await _execute_tool_with_budget(
                "hive_query",
                exec_params,
                tools=tools,
                configurable=configurable,
                summary="降级规则查询",
            )
            step = emit_step(
                "query",
                "ok" if res.get("status") in ("ok", "empty") else "failed",
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                title="规则降级执行",
                detail=res.get("error") or f"{FALLBACK_NOTICE}，返回 {len(res.get('rows') or [])} 行",
                task_id=task_id,
                role="query",
                tags=["规则降级", f"{len(res.get('rows') or [])} 行"],
            )
            return {
                "strategy": "fallback",
                "params": exec_params,
                "sql": compiled.sql,
                "display_sql": compiled.display_sql,
                "rows": list(res.get("rows") or []),
                "tool_result": res,
                "error": str(res.get("error") or ""),
                "error_code": "" if res.get("status") in ("ok", "empty") else str(res.get("status") or "UNAVAILABLE").upper(),
                "certified": False,
                "semantic_summary": _semantic_from_compiled(fb_spec, compiled, certified=False),
                "steps": upsert_step(steps, step),
            }

        err_msg = f"{FALLBACK_NOTICE}。模型 JSON 模式不可用（{cap.detail}）。"
        step = emit_step(
            "guard",
            "failed",
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            title="受控 NL2SQL",
            detail=err_msg,
            task_id=task_id,
            role="query",
            tags=["模型不可用"],
        )
        return {
            "error": err_msg,
            "error_code": "LLM_UNAVAILABLE",
            "rows": [],
            "tool_result": {"rows": [], "status": "unavailable", "error": err_msg},
            "steps": upsert_step(steps, step),
        }

    llm_out = await generate_json(system_prompt, prompt, client=llm_client, purpose=purpose)
    if not isinstance(llm_out, dict) or not str(llm_out.get("sql") or "").strip():
        err_msg = "模型未返回有效 SQL JSON"
        step = emit_step(
            "guard",
            "failed",
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            title="6 关 AST 安全护栏",
            detail=err_msg,
            task_id=task_id,
            role="query",
            attempt=2 if is_repair else 1,
            tags=["NL2SQL", "空输出"],
        )
        return {
            "raw_sql": None,
            "error": err_msg,
            "error_code": "EMPTY_SQL",
            "repair_attempts": 1 if is_repair else int(state.get("repair_attempts") or 0),
            "rows": [],
            "tool_result": {"rows": [], "status": "rejected", "error": err_msg},
            "steps": upsert_step(steps, step),
        }

    raw_sql = str(llm_out["sql"]).strip()
    explanation = str(llm_out.get("explanation") or "按已校验的模型 SQL 查询").strip()

    # Gate 1: 6-gate AST guard
    guard = validate_sql_ast(raw_sql, max_limit=max_rows)
    if not guard.allowed or not guard.rewritten_sql:
        reason = guard.reason or "未通过 6 关 AST 只读安全护栏校验"
        step = emit_step(
            "guard",
            "failed",
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            title="6 关 AST 安全护栏",
            detail=f"{'自修后仍被拦截' if is_repair else '首次拦截，准备自修'}：{reason}",
            task_id=task_id,
            role="query",
            attempt=2 if is_repair else 1,
            tags=["6 关 AST", "已拦截"],
        )
        return {
            "raw_sql": raw_sql,
            "sql": None,
            "display_sql": None,
            "error": reason,
            "error_code": "AST_REJECTED",
            "repair_attempts": 1 if is_repair else int(state.get("repair_attempts") or 0),
            "rows": [],
            "tool_result": {"rows": [], "status": "rejected", "error": reason},
            "steps": upsert_step(steps, step),
        }

    # Gate 2: Parameter binding & confirmed filter preservation
    try:
        bound_sql, bindings = bind_generated_sql(guard.rewritten_sql, clean_slots, question)
    except (ValueError, TypeError) as exc:
        reason = str(exc)
        step = emit_step(
            "guard",
            "failed",
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            title="参数绑定与范围校验",
            detail=f"{'自修后仍未通过' if is_repair else '首次未通过，准备自修'}：{reason}",
            task_id=task_id,
            role="query",
            attempt=2 if is_repair else 1,
            tags=["参数绑定", "已拦截"],
        )
        return {
            "raw_sql": raw_sql,
            "sql": None,
            "display_sql": None,
            "error": reason,
            "error_code": "BIND_REJECTED",
            "repair_attempts": 1 if is_repair else int(state.get("repair_attempts") or 0),
            "rows": [],
            "tool_result": {"rows": [], "status": "rejected", "error": reason},
            "steps": upsert_step(steps, step),
        }

    display_sql = guard.rewritten_sql
    step_guard = emit_step(
        "guard",
        "ok",
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        title="6 关 AST 安全护栏",
        detail="模型 SQL 经自修后通过 6 关 AST 与参数绑定校验" if is_repair else "模型 SQL 通过 6 关 AST 与参数绑定校验",
        task_id=task_id,
        role="query",
        attempt=2 if is_repair else 1,
        tags=["6 关 AST", "参数绑定", "自修通过" if is_repair else "已通过"],
    )
    steps = upsert_step(steps, step_guard)

    exec_params = {
        "sql": bound_sql,
        "params": bindings,
        "limit": max_rows,
        "engine": engine,
        "method": "model_sql",
    }
    res = await _execute_tool_with_budget(
        "hive_query",
        exec_params,
        tools=tools,
        configurable=configurable,
        summary=explanation,
    )
    res_status = str(res.get("status") or "unavailable")
    rows = list(res.get("rows") or [])
    tables = list(res.get("tables") or [])

    trace_item = {
        "step": int(task.get("step") or 1),
        "task_id": task_id,
        "role": "query",
        "attempt": 2 if is_repair else 1,
        "tool": "hive_query",
        "engine": engine,
        "strategy": "llm",
        "status": "ok" if res_status == "ok" else ("empty" if res_status == "empty" else "failed"),
        "elapsed_ms": float(res.get("elapsed_ms") or 0.0),
        "row_count": len(rows),
        "source": str(res.get("source") or "cpw_app"),
        "summary": res.get("error") or f"{explanation}，返回 {len(rows)} 行",
        "sql": res.get("sql") or bound_sql,
        "params": bindings,
    }
    emit_trace(trace_item)
    trace_list.append(trace_item)

    step_query = emit_step(
        "query",
        "ok" if res_status in ("ok", "empty") else "failed",
        elapsed_ms=float(res.get("elapsed_ms") or 0.0),
        title="只读查询执行",
        detail=res.get("error") or f"返回 {len(rows)} 行",
        task_id=task_id,
        role="query",
        attempt=2 if is_repair else 1,
        tags=["NL2SQL", *(f"⊞ {t}" for t in tables[:2]), f"{len(rows)} 行" if res_status in ("ok", "empty") else res_status],
    )
    steps = upsert_step(steps, step_query)

    sem_summary = dict(state.get("semantic_summary") or {})
    if tables:
        sem_summary["tables"] = tables
    sem_summary["certified"] = False

    err_code = ""
    if res_status == "query_error":
        err_code = "SQL_EXECUTION_ERROR"
    elif res_status == "timeout":
        err_code = "TIMEOUT"
    elif res_status == "rejected":
        err_code = "AST_REJECTED"
    elif res_status not in ("ok", "empty"):
        err_code = "DATA_SOURCE_UNAVAILABLE"

    return {
        "raw_sql": raw_sql,
        "sql": bound_sql,
        "display_sql": display_sql,
        "sql_bindings": bindings,
        "params": exec_params,
        "rows": rows,
        "tool_result": res,
        "error": str(res.get("error") or ""),
        "error_code": err_code,
        "repair_attempts": 1 if is_repair else int(state.get("repair_attempts") or 0),
        "actual_source": str(res.get("source") or "cpw_app"),
        "semantic_summary": sem_summary,
        "trace": trace_list,
        "steps": steps,
    }


async def execute_or_generate_node(state: QueryState, config: RunnableConfig) -> dict[str, Any]:
    """Node 2: Execute controlled tool/semantic query OR generate & run model_sql."""
    configurable = (config or {}).get("configurable") or {}
    if state.get("error") or state.get("out_of_range"):
        return {}

    strategy = str(state.get("strategy") or "fallback")
    if strategy == "model_sql":
        return await _generate_and_execute_model_sql(state, configurable, is_repair=False)

    tools = _resolve_tools(configurable)
    task = state.get("task") or {}
    task_id = str(task.get("task_id") or "query")
    tool_name = str(state.get("tool_name") or "hive_query")
    params = dict(state.get("params") or {})
    steps = list(state.get("steps") or [])
    trace_list = list(state.get("trace") or [])
    summary = str(task.get("summary") or task.get("question") or tool_name)

    # Mandatory AST check before executing any SQL through hive_query
    if tool_name == "hive_query":
        raw_sql = str(params.get("sql") or "")
        guard = validate_sql_ast(raw_sql, max_limit=int(params.get("limit") or 500))
        if not guard.allowed or not guard.rewritten_sql:
            err = guard.reason or "SQL 未通过 6 关 AST 安全护栏校验"
            step = emit_step(
                "guard",
                "failed",
                title="6 关 AST 安全护栏",
                detail=err,
                task_id=task_id,
                role="query",
                tags=["6 关 AST", "已拦截"],
            )
            return {
                "error": err,
                "error_code": "AST_REJECTED",
                "rows": [],
                "tool_result": {"rows": [], "status": "rejected", "error": err},
                "steps": upsert_step(steps, step),
            }
        params["sql"] = guard.rewritten_sql

    res = await _execute_tool_with_budget(
        tool_name,
        params,
        tools=tools,
        configurable=configurable,
        summary=summary,
    )
    res_status = str(res.get("status") or "unavailable")
    rows = list(res.get("rows") or [])
    engine = params.get("engine") or ENGINES.get(tool_name, "mysql")
    trace_strategy = "template" if (tool_name == "hive_query" and strategy != "fallback") else (
        "fallback" if strategy == "fallback" else "lookup"
    )
    trace_item = {
        "step": int(task.get("step") or 1),
        "task_id": task_id,
        "role": "query",
        "attempt": int(task.get("attempt") or 1),
        "tool": tool_name,
        "engine": engine,
        "strategy": trace_strategy,
        "status": "ok" if res_status == "ok" else ("empty" if res_status == "empty" else "failed"),
        "elapsed_ms": float(res.get("elapsed_ms") or 0.0),
        "row_count": len(rows),
        "source": str(res.get("source") or tool_name),
        "summary": res.get("error") or f"{summary}，取得 {len(rows)} 行",
        "sql": res.get("sql") or (params.get("sql") if tool_name == "hive_query" else None),
        "params": params.get("params", params),
    }
    emit_trace(trace_item)
    trace_list.append(trace_item)

    step_query = emit_step(
        "query",
        "ok" if res_status in ("ok", "empty") else "failed",
        elapsed_ms=float(res.get("elapsed_ms") or 0.0),
        title="只读查询执行",
        detail=res.get("error") or f"返回 {len(rows)} 行",
        task_id=task_id,
        role="query",
        tags=[tool_name, f"{len(rows)} 行" if res_status in ("ok", "empty") else res_status],
    )
    steps = upsert_step(steps, step_query)

    err_code = ""
    if res_status == "query_error":
        err_code = "SQL_EXECUTION_ERROR"
    elif res_status not in ("ok", "empty"):
        err_code = res_status.upper()

    return {
        "rows": rows,
        "tool_result": res,
        "error": str(res.get("error") or ""),
        "error_code": err_code,
        "actual_source": str(res.get("source") or tool_name),
        "trace": trace_list,
        "steps": steps,
    }


async def repair_if_needed_node(state: QueryState, config: RunnableConfig) -> dict[str, Any]:
    """Node 3: Up to 1-shot LLM SQL self-repair when model_sql fails AST/bind/DB execution."""
    if state.get("strategy") != "model_sql":
        return {}
    if int(state.get("repair_attempts") or 0) >= 1:
        return {}
    if state.get("error_code") not in ("AST_REJECTED", "BIND_REJECTED", "SQL_EXECUTION_ERROR", "EMPTY_SQL"):
        return {}
    configurable = (config or {}).get("configurable") or {}
    return await _generate_and_execute_model_sql(state, configurable, is_repair=True)


def _validate_realtime_completed(
    rows: list[dict[str, Any]],
    window: dict[str, Any],
    metric: str,
    coverage: dict[str, Any],
    limitations: list[str],
) -> tuple[list[dict[str, Any]], str]:
    """Validate unique completed realtime window & derive energy_kwh if requested."""
    if len(rows) != 1:
        raise ValueError("未取得唯一的最新已完成窗口。")
    row = dict(rows[0])
    if not row.get("completed"):
        raise ValueError("当前窗口尚未完成，无法固定同期与预测时段。")
    day = str(row["date"])[:10]
    slot = int(row["slot"])
    if not (VALID_DATE_MIN <= day <= VALID_DATE_MAX) or not (1 <= slot <= 96):
        raise ValueError("实时窗口超出业务时间范围。")
    if window.get("requested_date") and day != window["requested_date"]:
        raise ValueError("实时窗口与指定日期不符。")
    if window.get("requested_slot") is not None and slot != int(window["requested_slot"]):
        raise ValueError("最新已完成窗口与指定时段不符，未执行后续查询。")

    expected_start = datetime.fromisoformat(day).replace(tzinfo=SHANGHAI_TZ) + timedelta(minutes=(slot - 1) * 15)
    expected_end = expected_start + timedelta(minutes=15)
    if (
        datetime.fromisoformat(str(row["window_start"])) != expected_start
        or datetime.fromisoformat(str(row["window_end"])) != expected_end
    ):
        raise ValueError("实时窗口的起止时间与上海业务时段不一致。")

    # Validate measurement value for requested metric
    eff_unit = _UNIT_BY_METRIC.get(metric, "kW")
    if metric == "energy_kwh":
        if row.get("energy_kwh") is None:
            load_val = row.get("charge_load_kw")
            if load_val is None or not math.isfinite(float(load_val)) or float(load_val) < 0:
                raise ValueError("最新窗口缺少有效的负荷实测值，无法换算充电量。")
            row["energy_kwh"] = round(float(load_val) * 0.25, 4)
        val = row["energy_kwh"]
        if not math.isfinite(float(val)) or float(val) < 0:
            raise ValueError("最新窗口缺少有效的 kWh 实测值。")
        eff_unit = "kWh"
    elif metric in ("veh_count", "charging_veh_count"):
        val = row.get(metric)
        if val is None or not math.isfinite(float(val)) or float(val) < 0:
            raise ValueError(f"最新窗口缺少有效的 {metric} 实测值。")
        eff_unit = "辆"
    else:
        if (
            row.get("unit") not in (None, "kW")
            or row.get("charge_load_kw") is None
            or not math.isfinite(float(row["charge_load_kw"]))
            or float(row["charge_load_kw"]) < 0
        ):
            raise ValueError("最新窗口缺少有效的 kW 实测值。")
        eff_unit = "kW"

    obs = row.get("observed_count")
    grid_cnt = row.get("grid_count")
    if obs is None or grid_cnt is None or not (0 < int(obs) <= int(grid_cnt)):
        raise ValueError("无法确认已观测的网格数量。")

    stale = bool(row.get("stale", False))
    if stale:
        limitations.append("实时统计已过期（stale），仅显示最后一次观测。")

    window.clear()
    window.update(
        {
            "date": day,
            "slot": slot,
            "window_start": expected_start.isoformat(),
            "window_end": expected_end.isoformat(),
            "timezone": "Asia/Shanghai",
            "completed": True,
            "stale": stale,
        }
    )
    coverage.update(
        {
            "grid_count": int(grid_cnt),
            "observed_count": int(obs),
            "missing_count": row.get("missing_count", int(grid_cnt) - int(obs)),
        }
    )
    return [row], eff_unit


def _validate_multi_day_history(
    rows: list[dict[str, Any]],
    window: dict[str, Any],
    params: dict[str, Any],
    metric: str,
    details: bool,
    coverage: dict[str, Any],
) -> list[dict[str, Any]]:
    """Validate multi-day historical summary or grid-level details for ANY supported metric."""
    mspec = _HISTORY_METRICS.get(metric) or _HISTORY_METRICS["charge_load_kw"]
    qparams = params.get("params") or {}
    start_dt = date.fromisoformat(str(qparams["start_date"])[:10])
    end_dt = date.fromisoformat(str(qparams["end_date"])[:10])
    num_days = (end_dt - start_dt).days + 1
    expected_days = {(start_dt + timedelta(days=offset)).isoformat() for offset in range(num_days)}

    returned_days = {str(r.get("date"))[:10] for r in rows}
    if returned_days != expected_days:
        raise ValueError("历史日期不全，无法按指定天数比较。")

    expected_slot = window.get("slot")
    if expected_slot is not None and any(r.get("slot") != expected_slot for r in rows):
        raise ValueError("历史时段错位，无法按同一时段比较。")

    if details:
        if len({(str(r.get("date"))[:10], r.get("grid_id")) for r in rows}) != len(rows):
            raise ValueError("同一日期与网格出现重复观测。")
        mcol = mspec.missing_col
        if expected_slot is not None:
            if any(not r.get("grid_id") or r.get(mcol) not in (0, 1) for r in rows):
                raise ValueError("网格编号或缺测标记不完整。")
    else:
        if len(rows) != len(expected_days) or any(r.get("record_count") != r.get("grid_count") for r in rows):
            raise ValueError("同期汇总包含重复记录。")
        for r in rows:
            obs = r.get("observed_count")
            gcnt = r.get("grid_count")
            val = r.get(mspec.key)
            if obs is None or gcnt is None or not (0 < int(obs) <= int(gcnt)) or val is None:
                raise ValueError("存在整段缺测，不能以零代替缺测。")
        coverage["observed_by_day"] = {str(r["date"])[:10]: int(r["observed_count"]) for r in rows}

    coverage.update(
        {
            "start_date": min(expected_days),
            "end_date": max(expected_days),
            "days": len(expected_days),
            "metric": mspec.key,
        }
    )
    return rows


def _validate_published_forecast(
    rows: list[dict[str, Any]],
    window: dict[str, Any],
    res: dict[str, Any],
    coverage: dict[str, Any],
) -> list[dict[str, Any]]:
    """Validate published forecast batch uniqueness, alignment, and zero backtest/placeholder leakage."""
    if res.get("placeholder") or res.get("baseline_note") or res.get("mode") == "placeholder":
        raise ValueError("当前仅有替代基线，无法据此判定已发布的过载或排队风险。")

    # Defensively strip any backtest actuals/errors so published evidence never leaks ground truth
    sanitized: list[dict[str, Any]] = []
    for raw in rows:
        item = dict(raw)
        item.pop("actual_kw", None)
        item.pop("error_kw", None)
        sanitized.append(item)

    targets = set(window.get("target_slots") or [])
    target_date = str(window.get("date") or window.get("target_date") or "")
    if any(str(r.get("target_date") or "")[:10] != target_date or r.get("target_slot") not in targets for r in sanitized):
        raise ValueError("预测时段与目标窗口错位。")
    if {r["target_slot"] for r in sanitized} != targets:
        raise ValueError("预测未覆盖全部目标时段。")
    if len({(r.get("grid_id"), r.get("target_slot")) for r in sanitized}) != len(sanitized):
        raise ValueError("同一预测时段和网格存在重复记录。")

    batches = {(r.get("model_name"), r.get("issued_at"), r.get("batch_id")) for r in sanitized}
    if len(batches) != 1 or not all(next(iter(batches))):
        raise ValueError("预测缺少可核实的模型或批次，或混入多个发布批次。")

    model, issued, batch = next(iter(batches))
    target_list = list(window.get("target_slots") or [])
    if any(r.get("horizon") != target_list.index(r["target_slot"]) + 1 for r in sanitized):
        raise ValueError("发布步长与请求的预测范围不匹配。")

    if window.get("issued_before"):
        end_dt = datetime.fromisoformat(str(window["issued_before"]))
        issued_dt = datetime.fromisoformat(str(issued))
        if not (end_dt - timedelta(minutes=15) <= issued_dt <= end_dt):
            raise ValueError("预测发布时间与滚动预测的起算窗口不一致。")

    has_queue_fields = any(
        r.get("predicted_charging_veh_count") is not None and r.get("pile_count") is not None
        for r in sanitized
    )
    overload_thresholds = {r.get("overload_threshold") for r in sanitized if r.get("overload_threshold") is not None}
    queue_thresholds = {r.get("queue_threshold") for r in sanitized if r.get("queue_threshold") is not None}

    coverage.update(
        {
            "model": model,
            "issued_at": issued,
            "batch_id": batch,
            "grid_count": len({r["grid_id"] for r in sanitized}),
            "has_queue_fields": has_queue_fields,
            "overload_threshold": next(iter(overload_thresholds)) if len(overload_thresholds) == 1 else None,
            "queue_threshold": next(iter(queue_thresholds)) if len(queue_thresholds) == 1 else None,
        }
    )
    return sanitized


def _validate_street_curve(
    rows: list[dict[str, Any]],
    window: dict[str, Any],
    scope: dict[str, str],
    coverage: dict[str, Any],
    limitations: list[str],
) -> list[dict[str, Any]]:
    """Validate 96-slot street curve, fill gaps with None (never 0), and attach missing notices."""
    target_date = str(window.get("date") or "")[:10]
    if target_date and any(r.get("date") and str(r["date"])[:10] != target_date for r in rows):
        raise ValueError("点查日期与请求不一致。")

    by_slot: dict[int, dict[str, Any]] = {}
    for r in rows:
        raw_slot = r.get("slot")
        if raw_slot is None:
            raise ValueError("街道曲线缺少时段编号，无法可靠汇总。")
        slot_num = int(raw_slot)
        if not (1 <= slot_num <= 96) or slot_num in by_slot:
            raise ValueError("街道曲线出现重复或无效时段，无法可靠汇总。")
        by_slot[slot_num] = dict(r)

    missing = [n for n in range(1, 97) if by_slot.get(n, {}).get("charge_load_kw") is None]
    partial = sorted(
        n for n, r in by_slot.items() if r.get("missing_count") or r.get("missing_power")
    )
    coverage.update(
        {
            "rows": len(rows),
            "时段数": len(rows),
            "图表时段数": 96,
            "无负荷记录的时段": missing,
            "部分网格缺测的时段": partial,
        }
    )
    if len(missing) == 96:
        raise ValueError("全天负荷均缺测，无法计算日均或峰值。")
    if missing:
        limitations.append(f"有 {len(missing)} 个时段无负荷记录，已保留空值，未按零填充。")
    if partial:
        limitations.append(f"第 {', '.join(map(str, partial))} 段存在网格缺测，汇总仅含有效观测。")
    if not any("missing_count" in r or "missing_power" in r for r in rows):
        limitations.append("来源未提供网格缺测标记，时段齐全不代表网格观测完整。")

    filled: list[dict[str, Any]] = []
    for slot_num in range(1, 97):
        if slot_num in by_slot:
            filled.append(by_slot[slot_num])
        else:
            gap_row: dict[str, Any] = {
                "slot": slot_num,
                "date": target_date,
                "charge_load_kw": None,
            }
            if scope.get("district"):
                gap_row["district"] = scope["district"]
            if scope.get("street"):
                gap_row["street"] = scope["street"]
            filled.append(gap_row)
    return filled


def inspect_coverage_node(state: QueryState, config: RunnableConfig) -> dict[str, Any]:
    """Node 4: Unified coverage inspection & standardized EvidenceRecord construction."""
    task = _as_dict(state.get("task"))
    task_id = str(task.get("task_id") or "query")
    turn_id = str(state.get("turn_id") or "turn")
    question = str(task.get("question") or "").strip()
    strategy = str(state.get("strategy") or "fallback")
    tool_name = str(state.get("tool_name") or "hive_query")
    goal = str(state.get("goal") or "")
    scope = _normalize_scope_param(state.get("scope"))
    window = _as_dict(state.get("window"))
    params = _as_dict(state.get("params"))
    slots = _as_dict(state.get("slots"))
    metric = str(state.get("metric") or "")
    unit = str(state.get("unit") or "")
    expected_source = str(state.get("expected_source") or ENGINES.get(tool_name, "mysql"))
    display_sql = state.get("display_sql") or state.get("sql")
    res = _as_dict(state.get("tool_result"))
    rows = list(state.get("rows") or [])
    steps = list(state.get("steps") or [])
    trace_list = list(state.get("trace") or [])
    semantic_summary = _as_dict(state.get("semantic_summary"))
    certified = bool(state.get("certified", False))

    limitations: list[str] = []
    if strategy == "fallback" and not state.get("error"):
        limitations.append(f"{FALLBACK_NOTICE}，当前按保守规则降级执行。")
    if strategy == "model_sql" and int(state.get("repair_attempts") or 0) > 0:
        limitations.append("模型 SQL 经 1 次自动修复后通过安全护栏与执行校验。")

    coverage: dict[str, Any] = {"rows": len(rows)}
    error = str(state.get("error") or res.get("error") or "")
    error_code = str(state.get("error_code") or "")

    # Determine baseline status
    if state.get("out_of_range"):
        status = "out_of_range"
    elif error_code in ("FORBIDDEN_QUERY", "SCOPE_MISMATCH", "MISSING_SCOPE", "AST_REJECTED", "BIND_REJECTED", "EMPTY_SQL", "SQL_EXECUTION_ERROR"):
        status = "insufficient"
    elif error_code in ("LLM_UNAVAILABLE", "TIMEOUT", "UNAVAILABLE", "DATA_SOURCE_UNAVAILABLE"):
        status = "unavailable"
    else:
        raw_status = str(res.get("status") or ("ok" if rows else "empty"))
        if raw_status in ("timeout", "unavailable"):
            status = "unavailable"
        elif raw_status == "rejected":
            status = "insufficient"
        elif raw_status in ("ok", "empty"):
            status = "ok" if rows else "empty"
        else:
            status = "unavailable"

    # Run strict unified coverage checks when rows returned cleanly
    if status == "ok" and rows:
        try:
            # 1. Truncation check (<= 500 rows)
            if res.get("truncated") or len(rows) > 500:
                raise ValueError("数据被截断或达到 500 行上限，不能用前 500 行推断总体，请缩小范围后重试。")

            # 2. All-NULL single-row aggregate cleanup (never treat NULL as 0)
            if strategy in ("semantic", "model_sql", "fallback") and all(
                all(v is None for v in row.values()) for row in rows
            ):
                rows = []
                status = "empty"
                limitations.append("该范围没有有效测量值，未按零计算。")
            else:
                # 3. Scope consistency check (unless multi-district comparison)
                is_multi_cmp = len(slots.get("compare_districts") or []) >= 2
                if scope and not is_multi_cmp:
                    strict_scope = goal in ("latest", "forecast", "curve", "grid_latest", "street_daily")
                    for row in rows:
                        for key, expected_val in scope.items():
                            if strict_scope or key in row:
                                if row.get(key) is not None and str(row.get(key)) != str(expected_val):
                                    raise ValueError("返回数据的地区或网格与请求范围不一致，已停止展示。")

                # 4. Goal-specific strict inspections
                if goal == "latest":
                    rows, unit = _validate_realtime_completed(rows, window, metric, coverage, limitations)
                elif goal in ("history", "details"):
                    rows = _validate_multi_day_history(
                        rows, window, params, metric, goal == "details", coverage
                    )
                elif goal == "forecast":
                    rows = _validate_published_forecast(rows, window, res, coverage)
                elif goal == "curve":
                    rows = _validate_street_curve(rows, window, scope, coverage, limitations)
                elif goal in ("grid_latest", "street_daily"):
                    target_date = str(window.get("date") or "")[:10]
                    if target_date and any(r.get("date") and str(r["date"])[:10] != target_date for r in rows):
                        raise ValueError("点查日期与请求不一致。")
                    if res.get("fallback_used"):
                        limitations.append("HBase 未启用，已回退至 MySQL 读取。")
                elif goal == "locked_streets":
                    expected_keys = [
                        (str(pair[0]), str(pair[1]))
                        for pair in ((task.get("extra_params") or {}).get("street_keys") or [])
                        if isinstance(pair, (list, tuple)) and len(pair) == 2
                    ]
                    if expected_keys:
                        order_map = {k: idx for idx, k in enumerate(expected_keys)}
                        rows = [r for r in rows if (str(r.get("district") or ""), str(r.get("street") or "")) in order_map]
                        rows.sort(key=lambda r: order_map[(str(r.get("district") or ""), str(r.get("street") or ""))])
                        if len(rows) < len(expected_keys):
                            limitations.append(
                                f"原有 {len(expected_keys)} 个街道中只有 {len(rows)} 个有记录，未用其他街道替换。"
                            )
                elif goal.startswith("forecast_"):
                    if res.get("placeholder") or res.get("baseline_note"):
                        limitations.append(str(res.get("baseline_note") or "占位预测/基线结果，不作为正式预警依据。"))
                elif goal.startswith("realtime_"):
                    if rows:
                        r0 = rows[0]
                        if r0.get("date"):
                            window["date"] = str(r0["date"])[:10]
                        elif window.get("requested_date"):
                            window["date"] = str(window["requested_date"])[:10]
                        if r0.get("slot") is not None:
                            window["slot"] = int(r0["slot"])
                        elif window.get("requested_slot") is not None:
                            window["slot"] = int(window["requested_slot"])
                        if r0.get("window_start"):
                            window["window_start"] = str(r0["window_start"])
                        if r0.get("window_end"):
                            window["window_end"] = str(r0["window_end"])
                    if res.get("stale") or (rows and rows[0].get("stale")):
                        window["stale"] = True
                        limitations.append("实时统计已过期（stale），仅显示最后一次观测。")
        except (TypeError, KeyError, ValueError, OverflowError) as exc:
            status = "insufficient"
            msg = str(exc)
            error = msg if isinstance(exc, ValueError) and msg and msg[:1] >= "\u4e00" else "数据字段或时间格式不完整，无法核验。"
            error_code = "INVALID_RESULT"
            rows = []

    if status == "empty" and not error:
        error = {
            "forecast": "目标时段尚未发布预测，无法判断过载或排队风险。",
            "latest": "没有已完成的实时窗口，未推测时段。",
            "history": "历史同期没有返回观测记录。",
            "details": "没有可复核的网格明细。",
        }.get(goal, "该范围没有返回记录。")

    if status != "ok":
        rows = []

    actual_source = str(res.get("source") or state.get("actual_source") or "未执行")
    mode = str(res.get("mode") or ("placeholder" if res.get("placeholder") else "real"))
    data_time = res.get("data_time") or window.get("date") or slots.get("data_date")

    if trace_list:
        final_trace = dict(trace_list[-1])
        final_trace["status"] = "skipped" if status == "out_of_range" else (status if status in ("ok", "empty") else "failed")
        if error:
            final_trace["summary"] = error
        trace_list[-1] = final_trace
    else:
        final_trace = {
            "step": int(task.get("step") or 1),
            "task_id": task_id,
            "role": "query",
            "attempt": int(task.get("attempt") or 1),
            "tool": tool_name,
            "engine": expected_source if actual_source != "未执行" else None,
            "strategy": "llm" if strategy == "model_sql" else ("fallback" if strategy == "fallback" else ("template" if tool_name == "hive_query" else "lookup")),
            "status": "skipped" if status == "out_of_range" else (status if status in ("ok", "empty") else "failed"),
            "elapsed_ms": float(res.get("elapsed_ms") or 0.0),
            "row_count": len(rows),
            "source": actual_source,
            "summary": error or f"返回 {len(rows)} 行",
            "sql": display_sql,
            "params": params.get("params", params),
        }
        trace_list.append(final_trace)

    if semantic_summary:
        semantic_summary["certified"] = certified

    evidence: EvidenceRecord = {
        "evidence_id": f"{turn_id}.{task_id}",
        "task_id": task_id,
        "question": question,
        "expected_source": expected_source,
        "actual_source": actual_source,
        "mode": mode,
        "strategy": strategy,
        "certified": certified,
        "scope": scope,
        "window": window,
        "coverage": coverage,
        "unit": unit,
        "metric": metric,
        "sql": display_sql,
        "status": status,
        "error": error,
        "error_code": error_code,
        "limitations": limitations,
        "rows": rows,
        "data_time": str(data_time) if data_time is not None else None,
        "semantic": semantic_summary,
        "trace": final_trace,
    }

    step_inspect = emit_step(
        "inspect_coverage",
        "ok" if status in ("ok", "empty") else ("skipped" if status == "out_of_range" else "failed"),
        title="数据覆盖质检",
        detail=error or f"质检通过，产出 {len(rows)} 行标准证据",
        task_id=task_id,
        role="query",
        tags=[f"status={status}", "认证口径" if certified else "非认证/降级"],
    )
    steps = upsert_step(steps, step_inspect)

    return {
        "rows": rows,
        "error": error,
        "error_code": error_code,
        "unit": unit,
        "window": window,
        "semantic_summary": semantic_summary,
        "evidence": evidence,
        "trace": trace_list,
        "steps": steps,
    }


def _build_diagnostic_query(
    explicit_goal: str,
    scope: dict[str, str],
    extra: dict[str, Any],
    slots: ExtractedSlots,
    tools: dict[str, BaseAgentTool],
    question: str,
    source_hint: str,
) -> dict[str, Any] | None:
    """Build certified read-only SQL templates for fault_missing & supply_gap sub-queries."""
    target_date = str(extra.get("date") or slots.data_date or VALID_DATE_MAX)[:10]
    engine, expected_source = _pick_sql_engine(question, source_hint, extra, tools, prefer_hive=False)
    slot_from = _safe_slot_int(extra.get("fault_slot_from"), 69) or 69
    slot_to = _safe_slot_int(extra.get("fault_slot_to"), 80) or 80
    base_start = str(extra.get("baseline_start") or "2026-09-02")
    base_end = str(extra.get("baseline_end") or "2026-09-06")

    sql = ""
    params: dict[str, Any] = {}
    limit = 500
    metric = ""
    unit = ""
    tables: list[str] = ["dws_panel"]
    grain = "slot"

    if explicit_goal == "fault_actual":
        sql = (
            "SELECT slot, SUM(charge_load_kw) AS charge_load_kw "
            "FROM dws_panel WHERE date = :p1 GROUP BY slot ORDER BY slot ASC LIMIT 100"
        )
        params = {"p1": target_date}
        metric, unit, tables = "charge_load_kw", "kW", ["dws_panel"]
    elif explicit_goal == "fault_baseline":
        sql = (
            "SELECT sub.slot AS slot, AVG(sub.slot_load_kw) AS baseline_load_kw "
            "FROM (SELECT p.date AS date, p.slot AS slot, SUM(p.charge_load_kw) AS slot_load_kw "
            "FROM dws_panel AS p WHERE p.date BETWEEN :p1 AND :p2 GROUP BY p.date, p.slot) AS sub "
            "GROUP BY sub.slot ORDER BY sub.slot ASC LIMIT 100"
        )
        params = {"p1": base_start, "p2": base_end}
        metric, unit, tables = "baseline_load_kw", "kW", ["dws_panel"]
    elif explicit_goal == "fault_slots":
        sql = (
            "SELECT slot, SUM(missing_power) AS missing_power_count, COUNT(*) AS total_grid_slots "
            "FROM dws_panel WHERE date = :p1 AND slot BETWEEN :p2 AND :p3 "
            "GROUP BY slot ORDER BY slot ASC LIMIT 100"
        )
        params = {"p1": target_date, "p2": slot_from, "p3": slot_to}
        metric, unit, tables = "missing_power_count", "条", ["dws_panel"]
    elif explicit_goal == "fault_districts":
        sql = (
            "SELECT g.district AS district, "
            "SUM(CASE WHEN p.date = :p1 THEN p.charge_load_kw ELSE 0 END) AS actual_window_load_kw, "
            "SUM(CASE WHEN p.date BETWEEN :p2 AND :p3 THEN p.charge_load_kw ELSE 0 END) / 5.0 AS baseline_window_load_kw, "
            "SUM(CASE WHEN p.date = :p1 THEN p.missing_power ELSE 0 END) AS missing_power_count "
            "FROM dws_panel AS p JOIN dim_grid AS g ON p.grid_id = g.grid_id "
            "WHERE p.date BETWEEN :p2 AND :p1 AND p.slot BETWEEN :p4 AND :p5 "
            "GROUP BY g.district ORDER BY missing_power_count DESC LIMIT 50"
        )
        params = {"p1": target_date, "p2": base_start, "p3": base_end, "p4": slot_from, "p5": slot_to}
        limit, metric, unit, tables, grain = 500, "missing_power_count", "条", ["dws_panel", "dim_grid"], "district"
    elif explicit_goal == "quality_summary":
        sql = (
            "SELECT date, metric_key, numerator, denominator, metric_value, unit, source_table, note "
            "FROM ads_quality WHERE date = :p1 ORDER BY metric_key ASC LIMIT 50"
        )
        params = {"p1": target_date}
        limit, metric, unit, tables, grain = 500, "metric_value", "ratio", ["ads_quality"], "metric"
    elif explicit_goal == "slot_missing":
        sql = (
            "SELECT slot, SUM(missing_power) AS missing_power_count, "
            "SUM(missing_vehicle) AS missing_vehicle_count, SUM(missing_pile) AS missing_pile_count, "
            "COUNT(*) AS total_count, SUM(missing_power) / NULLIF(COUNT(*), 0) AS missing_rate "
            "FROM dws_panel WHERE date = :p1 GROUP BY slot ORDER BY slot ASC LIMIT 100"
        )
        params = {"p1": target_date}
        metric, unit, tables = "missing_power_count", "条", ["dws_panel"]
    elif explicit_goal == "district_missing":
        sql = (
            "SELECT g.district AS district, SUM(p.missing_power) AS missing_power_count, "
            "COUNT(*) AS total_count, SUM(p.missing_power) / NULLIF(COUNT(*), 0) AS missing_rate "
            "FROM dws_panel AS p JOIN dim_grid AS g ON p.grid_id = g.grid_id "
            "WHERE p.date = :p1 GROUP BY g.district ORDER BY missing_power_count DESC LIMIT 50"
        )
        params = {"p1": target_date}
        limit, metric, unit, tables, grain = 500, "missing_power_count", "条", ["dws_panel", "dim_grid"], "district"
    elif explicit_goal == "dual_capacity":
        sql = (
            "SELECT status, SUM(rated_power_kw) AS capacity_kw, COUNT(*) AS pile_count "
            "FROM dim_pile_info GROUP BY status LIMIT 50"
        )
        params = {}
        limit, metric, unit, tables, grain = 500, "capacity_kw", "kW", ["dim_pile_info"], "status"
    elif explicit_goal == "gap_top":
        top_n = max(1, min(20, _safe_int(extra.get("top_n"), slots.top_n or 10) or 10))
        if scope.get("district"):
            sql = (
                "SELECT gap.grid_id AS grid_id, g.district AS district, g.street AS street, "
                "gap.gap_score AS gap_score, gap.idle_score AS idle_score, "
                "gap.demand_score AS demand_score, gap.supply_score AS supply_score, "
                "gap.pressure_score AS pressure_score "
                "FROM ads_grid_gap AS gap JOIN dim_grid AS g ON gap.grid_id = g.grid_id "
                "WHERE gap.date = :p1 AND g.district = :p2 "
                f"ORDER BY gap.gap_score DESC, gap.grid_id ASC LIMIT {top_n}"
            )
            params = {"p1": target_date, "p2": scope["district"]}
        else:
            sql = (
                "SELECT gap.grid_id AS grid_id, g.district AS district, g.street AS street, "
                "gap.gap_score AS gap_score, gap.idle_score AS idle_score, "
                "gap.demand_score AS demand_score, gap.supply_score AS supply_score, "
                "gap.pressure_score AS pressure_score "
                "FROM ads_grid_gap AS gap JOIN dim_grid AS g ON gap.grid_id = g.grid_id "
                "WHERE gap.date = :p1 "
                f"ORDER BY gap.gap_score DESC, gap.grid_id ASC LIMIT {top_n}"
            )
            params = {"p1": target_date}
        limit, metric, unit, tables, grain = 500, "gap_score", "score", ["ads_grid_gap", "dim_grid"], "grid"
    elif explicit_goal == "gap_districts":
        threshold = _safe_float(extra.get("high_gap_threshold"), 60.0)
        if threshold is None:
            threshold = 60.0
        sql = (
            "SELECT g.district AS district, COUNT(*) AS high_gap_grid_count, "
            "AVG(gap.gap_score) AS avg_gap_score "
            "FROM ads_grid_gap AS gap JOIN dim_grid AS g ON gap.grid_id = g.grid_id "
            "WHERE gap.date = :p1 AND gap.gap_score >= :p2 "
            "GROUP BY g.district ORDER BY high_gap_grid_count DESC, avg_gap_score DESC LIMIT 50"
        )
        params = {"p1": target_date, "p2": threshold}
        limit, metric, unit, tables, grain = 500, "high_gap_grid_count", "个", ["ads_grid_gap", "dim_grid"], "district"
    elif explicit_goal == "gap_idle":
        sql = (
            "SELECT gap.grid_id AS grid_id, g.district AS district, g.street AS street, "
            "gap.idle_score AS idle_score, h.pile_count AS pile_count, h.load_ratio AS load_ratio "
            "FROM ads_grid_gap AS gap JOIN dim_grid AS g ON gap.grid_id = g.grid_id "
            "JOIN ads_grid_heatmap AS h ON gap.grid_id = h.grid_id AND gap.date = h.date "
            "WHERE gap.date = :p1 AND h.pile_count > :p2 AND h.load_ratio IS NOT NULL "
            "ORDER BY gap.idle_score DESC, h.pile_count DESC, gap.grid_id ASC LIMIT 10"
        )
        params = {"p1": target_date, "p2": 0}
        limit, metric, unit, tables, grain = 500, "idle_score", "score", ["ads_grid_gap", "dim_grid", "ads_grid_heatmap"], "grid"
    else:
        return None

    display_sql = _inline_sql_params(sql, params)
    return {
        "strategy": "tool_lookup",
        "tool_name": "hive_query",
        "params": {"sql": sql, "params": params, "limit": limit, "engine": engine, "method": "template"},
        "sql": sql,
        "display_sql": display_sql,
        "repair_attempts": 0,
        "error": "",
        "error_code": "",
        "out_of_range": False,
        "goal": explicit_goal,
        "window": {"date": target_date},
        "metric": metric,
        "unit": unit,
        "expected_source": expected_source,
        "certified": True,
        "semantic_summary": {
            "metrics": [{"key": metric, "label": metric, "formula": explicit_goal, "unit": unit}],
            "filters": {**scope, "date": target_date},
            "grain": grain,
            "tables": tables,
            "playbook": None,
            "certified": True,
        },
    }


__all__ = [
    "ENGINES",
    "build_multi_day_history_sql",
    "execute_or_generate_node",
    "inspect_coverage_node",
    "repair_if_needed_node",
    "select_strategy_node",
]
