"""Read-only execution primitives shared by controlled business tools and the data agent."""

from __future__ import annotations

import asyncio

import math
import re
import time
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any


from app.agents.chart import slot_to_time_label
from app.agents.context import retrieve_relevant_tables
from app.agents.guard import validate_sql_ast
from app.agents.lexicon import (
    VALID_DATE_MAX,
    VALID_DATE_MIN,
    ExtractedSlots,
    extract_slots,
)
from app.agents.analysis.windows import compute_next_windows
from app.agents.query.conditions import (
    FAULT_GOALS, OutsideCoverage, apply_conditions, bind_direct_task, reconcile, standard_spec,
)
from app.agents.query.errors import display_error
from app.agents.query.sql import bind_generated_sql
from app.agents.query.state import EvidenceRecord, QueryState, QueryTaskInput
from app.agents.runtime.execution import sql_timeout
from app.agents.semantic.catalog import TABLE_CATALOG
from app.agents.semantic.compiler import compile_queryspec
from app.agents.semantic.dsl import QuerySpec
from app.agents.semantic.metrics import METRIC_REGISTRY, TRAFFIC_METRICS, get_metric
from app.agents.semantic.parser import parse_rule_based
from app.agents.settings import AgentSettings, get_agent_settings
from app.agents.tools import (
    BaseAgentTool,
    SQL_TOOL_NAME,
    build_default_tool_registry,
    canonical_tool_name,
    is_sql_tool,
    resolve_sql_tool,
)
from app.schemas.common import SHANGHAI_TZ
from app.data_sources.hbase_repo import GRID_QUALITY_FLAGS

ENGINES: dict[str, str] = {
    "realtime_stats": "realtime",
    "forecast_lookup": "forecast",
    "sql_query": "mysql",
    "hive_query": "hive",
    "hbase_lookup": "hbase",
}

_FORBIDDEN_OBJECT_RE = re.compile(
    r"(mysql\.user|information_schema|performance_schema|\bsys\.[a-z_]+|"
    r"\bdrop\s+table|\bdelete\s+from|\bupdate\s+\w+\s+set|\binsert\s+into|"
    r"\balter\s+table|\btruncate\s+table|\bsleep\s*\(|\bload_file\s*\()",
    re.IGNORECASE,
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


def _resolve_tools(configurable: dict[str, Any]) -> dict[str, BaseAgentTool]:
    tools = configurable.get("tools")
    if isinstance(tools, dict) and tools:
        return tools
    return build_default_tool_registry(ports=configurable.get("ports"))


def _resolve_settings(configurable: dict[str, Any]) -> AgentSettings:
    settings = configurable.get("settings")
    return settings if isinstance(settings, AgentSettings) else get_agent_settings()


def _remaining_seconds(configurable: dict[str, Any], default_budget: float = 10.0) -> float:
    deadline = configurable.get("deadline")
    if isinstance(deadline, (int, float)):
        return max(0.0, float(deadline) - time.monotonic())
    return default_budget


def _slots_to_dict(slots: ExtractedSlots) -> dict[str, Any]:
    return {
        "district": slots.district,
        "street": slots.street,
        "grid_id": slots.grid_id,
        "metric": slots.metric,
        "slot": slots.slot,
        "data_date": slots.data_date,
        "date_range": list(slots.date_range) if slots.date_range else None,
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
    if lower in {"rated_power_kw", "total_rated_power_kw", "total_power_kw"}:
        return "capacity_kw"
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


def _inline_sql_params(sql: str, params: dict[str, Any]) -> str:
    rendered = sql
    for key in sorted(params.keys(), key=len, reverse=True):
        val = params[key]
        lit = "'" + val.replace("\\", "\\\\").replace("'", "''") + "'" if isinstance(val, str) else str(val)
        rendered = re.sub(rf":{re.escape(key)}\b", lambda _: lit, rendered)
    return rendered


def build_multi_day_history_sql(
    scope: dict[str, str],
    window: dict[str, Any],
    days: int,
    details: bool,
    metric: str = "charge_load_kw",
) -> tuple[dict[str, Any], _HistoryMetricSpec]:
    """Build parameterized multi-day same-slot SQL on `dws_panel` for ANY supported metric."""
    spec = _HISTORY_METRICS[metric]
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
    note_sink: list[str] | None = None,
) -> tuple[str, str]:
    """Return `(execution_engine, expected_source)` honoring explicit `require_hive`.

    Automatic Hive preference only falls back to MySQL after recording the reason.
    An explicit Hive request (require_hive / source_hint=hive) never silently switches.
    """
    require_hive = bool(extra.get("require_hive"))
    if require_hive:
        return "hive", "hive"
    if source_hint == "mysql":
        return "mysql", "mysql"
    if source_hint == "hive":
        # Even when Hive is not ready, return hive so the execution reports the
        # truthful source failure instead of silently reading MySQL.
        return "hive", "hive"
    if prefer_hive:
        sql_tool = resolve_sql_tool(tools)
        if sql_tool is not None and sql_tool.source_status("hive") in ("ready", "mock"):
            return "hive", "hive"
        if note_sink is not None:
            note_sink.append("首选 Hive 当前不可用，已按自动来源改用 MySQL 读取。")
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
        "when grouping by build_year, filter WHERE build_year IS NOT NULL AND build_year > 0. "
        "Total rated power is SUM(dim_pile_info.rated_power_kw) AS capacity_kw. "
        "Use the requested GROUP BY, ranking direction and LIMIT top_n exactly.\n"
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
        and k in ("district", "street", "grid_id", "data_date", "slot", "top_n", "direction", "group_by",
                  "metric", "threshold", "op", "count_of", "threshold_scope", "compare_districts", "date_range", "slot_window")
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
        "certified": certified,
    }


async def select_strategy_node(state: QueryState, config: dict[str, Any]) -> dict[str, Any]:
    """Node 1: Select execution strategy & prepare controlled tool/semantic/model_sql inputs."""

    configurable = (config or {}).get("configurable") or {}
    tools = _resolve_tools(configurable)
    settings = _resolve_settings(configurable)


    task: QueryTaskInput = _as_dict(state.get("task"))
    question = str(task.get("question") or task.get("original_question") or "").strip()
    original = str(task.get("original_question") or question)

    source_hint = str(task.get("source_hint") or "auto").strip().lower()
    window_ref = _as_dict(task.get("window_ref"))
    extra = _as_dict(task.get("extra_params"))
    explicit_goal = str(task.get("goal") or extra.get("goal") or "").strip().lower()

    structured = bool(task.get("business") or task.get("action"))
    raw_slots = ExtractedSlots() if structured else extract_slots(question)
    condition_error = None
    try:
        if not structured:
            task = state["task"] = bind_direct_task(task, original)
        extra = reconcile(task, raw_slots, _normalize_metric_key)
    except (TypeError, ValueError, OverflowError) as exc:
        condition_error = exc
        extra = {}
    source_hint = extra.get("source") or (source_hint if condition_error else "auto")
    if source_hint == "auto" and task.get("preferred_source") in ("hive", "mysql") and explicit_goal not in (
            "forecast", "latest", "grid_latest", "grid_15min"):
        source_hint = task["preferred_source"]
    # Reuse the lexicon result, applying only already-validated business fields.
    slots = replace(raw_slots, **{key: extra[key] for key in (
        "district", "street", "grid_id", "metric", "slot", "compare_districts", "top_n",
        "threshold", "op", "count_of", "slot_window",
    ) if key in extra})
    if slots.compare_districts:
        slots.district = None
    if extra.get("date"):
        slots.data_date = extra["date"]
    slots.date_range = tuple(extra["date_range"]) if extra.get("date_range") else None
    if slots.slot is not None or slots.slot_window or "slot" in (extra.get("group_by") or []):
        slots.metric_ambiguous = False
        slots.time_explicit = True
    if (
        not structured and "负荷" in question and slots.metric in (None, "charge_load_kw")
        and any(k in question for k in ("全天", "一天", "24小时", "96时段", "变化", "趋势", "走势", "曲线", "波动"))
        and slots.slot is None and not slots.slot_window
    ):
        slots.metric = "charge_load_kw"
        slots.time_explicit = True
        slots.metric_ambiguous = False
    if structured and extra.get("group_by") == ["date"] and not (slots.data_date or slots.date_range):
        slots.date_range = (VALID_DATE_MIN, VALID_DATE_MAX)
        extra["date_range"] = list(slots.date_range)
    slots_dict = _slots_to_dict(slots)
    if extra.get("threshold_scope"):
        slots_dict["threshold_scope"] = extra["threshold_scope"]
    if extra.get("direction"):
        slots_dict["direction"] = extra["direction"]
    scope = {k: slots_dict[k] for k in ("district", "street", "grid_id") if slots_dict[k]}

    metric = _normalize_metric_key(slots.metric) or _normalize_metric_key(extra.get("metric")) or ""
    unit = _UNIT_BY_METRIC.get(metric, "")

    def _finish_error(
        err: str,
        *,
        code: str,
        out_of_range: bool = False,
        expected_source: str = "mysql",
        tool_name: str = SQL_TOOL_NAME,
        window: dict[str, Any] | None = None,
        goal: str = "",
    ) -> dict[str, Any]:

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
        }

    # 1. Upfront safety, scope & date-range guards
    if not question and not explicit_goal and not task.get("query_spec"):
        return _finish_error("查询子任务缺少问题描述。", code="INVALID_TASK")

    if _FORBIDDEN_OBJECT_RE.search(question) or _FORBIDDEN_OBJECT_RE.search(original):
        return _finish_error(
            "安全边界限制：仅允许对 18 张授权数据表进行只读分析查询，已拒绝访问系统表或危险操作。",
            code="FORBIDDEN_QUERY",
        )

    if condition_error is not None:
        outside = isinstance(condition_error, OutsideCoverage)
        reason = str(condition_error) if isinstance(condition_error, ValueError) else "查询条件格式不正确。"
        return _finish_error(reason, code="OUT_OF_RANGE" if outside else "INVALID_TASK",
                             out_of_range=outside, expected_source=source_hint)
    if explicit_goal == "curve" and (slots.date_range or slots.slot_window) and source_hint in ("auto", "mysql", "hive"):
        explicit_goal = "time"

    if (source_hint in ("hbase", "forecast", "realtime") or explicit_goal in ("latest", "curve", "forecast", "grid_latest", "street_daily")) and (
        extra.get("date_range") or extra.get("compare_districts") or extra.get("street_keys")
        or extra.get("threshold") is not None or extra.get("top_n")
    ):
        return _finish_error("指定来源不支持这些筛选、区间或排名条件。", code="INVALID_TASK", expected_source=source_hint)

    # Certified diagnostic templates, invoked by business tools only.
    if explicit_goal in FAULT_GOALS or explicit_goal in (
        "quality_summary",
        "slot_missing",
        "district_missing",
        "dual_capacity",
        "gap_top",
        "gap_districts",
        "gap_idle",
        "gap_energy",
    ):
        if source_hint not in ("auto", "hive", "mysql") or (
            scope and (explicit_goal not in ("gap_top", "gap_idle", "gap_energy") or "grid_id" in scope)
        ) or slots.slot or slots.date_range:
            return _finish_error("该诊断模板不支持指定来源或范围，未扩大范围查询。", code="INVALID_TASK")
        diag = _build_diagnostic_query(explicit_goal, scope, extra, slots, tools, question, source_hint)
        if diag is not None:

            diag["slots"] = slots_dict
            diag["scope"] = scope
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
        if source_hint not in ("auto", "hive", "mysql") or slots.date_range or slots.compare_districts:
            return _finish_error("指定来源或范围不支持历史同期查询。", code="INVALID_TASK")
        if metric and metric not in _HISTORY_METRICS:
            return _finish_error("指定指标不支持历史同期查询。", code="INVALID_TASK")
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
        source_notes: list[str] = []
        engine, expected_source = _pick_sql_engine(
            question, source_hint, extra, tools, prefer_hive=True, note_sink=source_notes
        )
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

        return {
            "strategy": "tool_lookup",
            "tool_name": SQL_TOOL_NAME,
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
            **({"source_note": source_notes[0]} if source_notes else {}),
            "semantic_summary": {
                "metrics": [{"key": mspec.key, "label": mspec.label, "formula": mspec.formula, "unit": mspec.unit}],
                "filters": {**scope, "date_range": [start_date, anchor_date], **({"slot": int(anchor_slot)} if anchor_slot is not None else {})},
                "grain": "grid_slot" if is_history_details else "date_slot",
                "tables": ["dws_panel", "dim_grid"],
                "certified": True,
            },
        }

    # 3. Controlled Forecast Lookup (`published` / `alerts` / `series` / `overview` / `rules` / `grid`)
    if source_hint == "forecast" or explicit_goal == "forecast":
        if source_hint not in ("auto", "forecast"):
            return _finish_error("指定来源不支持预测。", code="INVALID_TASK")
        fc_query = str(extra.get("query") or "published").strip().lower()
        horizon = extra.get("horizon", 1)
        experiment = str(extra.get("experiment") or "rolling").lower()
        if experiment not in ("rolling", "blind"):
            return _finish_error("未知预测模式。", code="INVALID_TASK", expected_source="forecast")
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
                first_slot = _safe_slot_int(extra.get("from_slot")) or _safe_slot_int(extra.get("slot")) or slots.slot
                if not first_slot:
                    return _finish_error("预测缺少起算窗口或目标时段，未采用默认时段。", code="INVALID_TASK",
                                         tool_name="forecast_lookup", expected_source="forecast")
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
            if ((extra.get("date") and extra["date"] != day)
                    or any(extra[key] != first_slot for key in ("slot", "from_slot") if key in extra)
                    or (extra.get("issued_before") and extra["issued_before"] != fc_window.get("issued_before"))):
                return _finish_error("指定的预测日期、目标时段或发布时间与起算窗口不一致。",
                                     code="INVALID_TASK", expected_source="forecast", tool_name="forecast_lookup")

            fc_params: dict[str, Any] = {
                "query": "published",
                "experiment": experiment,
                **scope,
                "date": day,
                "from_slot": first_slot,
                "horizon": horizon,
            }
            if fc_window.get("issued_before"):
                fc_params["issued_before"] = fc_window["issued_before"]
            fc_window["experiment"] = experiment
            goal = "forecast"
        else:
            day = str(extra.get("date") or slots.data_date or VALID_DATE_MAX)[:10]
            fc_params = {"query": fc_query, **scope, "date": day}
            if fc_query != "rules":
                fc_params["experiment"] = experiment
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
            if fc_query != "rules":
                fc_window["experiment"] = experiment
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

        eff_metric = "predicted_kw" if goal == "forecast_series" else (metric or "charge_load_kw")
        eff_unit = _UNIT_BY_METRIC.get(eff_metric, "kW")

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
                "certified": True,
            },
        }

    # 4. Controlled Realtime Stats (`completed` / `overview` / `alerts` / `rules` / `timeseries`)
    if source_hint == "realtime" or explicit_goal == "latest":
        if source_hint not in ("auto", "realtime"):
            return _finish_error("指定来源不支持实时查询。", code="INVALID_TASK")
        rt_query = str(extra.get("query") or "completed").strip().lower()
        rt_params: dict[str, Any] = {"query": rt_query, **scope}
        if rt_query == "completed" and metric and metric not in ("charge_load_kw", "energy_kwh", "veh_count", "charging_veh_count"):
            return _finish_error("实时已完成窗口不能直接提供该指标，需补齐对应测量值或容量。", code="INVALID_TASK",
                                 tool_name="realtime_stats", expected_source="realtime")
        req_date = extra.get("date") or slots.data_date
        req_slot = _safe_slot_int(extra.get("slot"), slots.slot)
        if rt_query != "rules":
            if req_date and not isinstance(req_date, (dict, list, bool)):
                rt_params["date"] = str(req_date)[:10]
            elif rt_query != "completed":
                rt_params["date"] = VALID_DATE_MAX
            if req_slot is not None:
                rt_params["slot"] = req_slot

        rt_window: dict[str, Any] = {}
        if req_date and not isinstance(req_date, (dict, list, bool)):
            rt_window["requested_date"] = str(req_date)[:10]
        if req_slot is not None:
            rt_window["requested_slot"] = req_slot

        eff_metric = metric or "charge_load_kw"
        eff_unit = _UNIT_BY_METRIC.get(eff_metric, "kW")
        goal = "latest" if rt_query == "completed" else f"realtime_{rt_query}"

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
                "certified": True,
            },
        }

    # 5. Controlled HBase Point Lookup (`street_15min` / `street_daily` / `grid_latest` / `grid_15min`)
    is_grid_snapshot = explicit_goal == "grid_latest" or extra.get("lookup_type") == "grid_latest"
    is_grid_15min = explicit_goal in ("grid_15min", "grid_curve") or extra.get("lookup_type") == "grid_15min"
    is_street_lookup = (
        explicit_goal in ("curve", "street_daily")
        or extra.get("lookup_type") in ("street_15min", "street_daily")
    )
    if source_hint == "hbase" and not structured:
        is_grid_snapshot |= bool(scope.get("grid_id"))
        is_street_lookup |= bool(scope.get("street") and not is_grid_snapshot)
    daily = (explicit_goal == "street_daily" or extra.get("lookup_type") == "street_daily"
             or (not structured and metric == "energy_kwh" and "slot" not in (extra.get("group_by") or [])))
    if is_grid_15min:
        if (scope.get("street") and not scope.get("grid_id")) or (
            metric and metric not in {
                "charge_load_kw", "veh_count", "charging_veh_count", "energy_kwh", "load_ratio", "capacity_kw",
            }
        ) or slots.date_range or slots.slot_window or slots.top_n or extra.get("intent") == "ranking" \
                or extra.get("threshold") is not None:
            if source_hint == "hbase":
                return _finish_error("HBase 网格分时接口仅支持单网格、单日点查或负荷 96 段曲线。",
                                     code="INVALID_TASK", expected_source="hbase", tool_name="hbase_lookup")
            is_grid_15min = False
    if is_street_lookup and (
        (metric and metric != ("energy_kwh" if daily else "charge_load_kw"))
        or (scope.get("district") and not scope.get("street") and extra.get("group_by") == ["slot"])
        or slots.date_range or slots.slot_window or slots.top_n or extra.get("intent") == "ranking"
    ):
        if source_hint == "hbase":
            return _finish_error("指定的 HBase 街道接口不支持该指标、时段或排名条件。",
                                 code="INVALID_TASK", expected_source="hbase", tool_name="hbase_lookup")
        is_street_lookup = False
    if source_hint == "hbase" and not (is_grid_snapshot or is_grid_15min or is_street_lookup):
        return _finish_error(
            "HBase 仅支持街道 96 段曲线、街道日汇总、网格最新快照和单网格单日分时点查，请补充街道或网格编号。",
            code="MISSING_SCOPE",
            expected_source="hbase",
            tool_name="hbase_lookup",
        )

    if (is_grid_snapshot or is_grid_15min or is_street_lookup) and source_hint not in ("hive", "mysql"):
        if is_grid_snapshot and not scope.get("grid_id") or is_grid_15min and not scope.get("grid_id") or (
            not is_grid_snapshot and not is_grid_15min and not (scope.get("district") and scope.get("street"))
        ):
            return _finish_error("HBase 点查缺少街镇或网格编号。", code="MISSING_SCOPE",
                                 expected_source="hbase", tool_name="hbase_lookup")
        if (slots.slot is not None and not is_grid_15min) or slots.date_range:
            return _finish_error("该点查不支持指定的区间或时段。", code="INVALID_TASK",
                                 expected_source="hbase", tool_name="hbase_lookup")
        require_hbase = bool(extra.get("require_hbase"))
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
        elif is_grid_15min:
            if not (extra.get("date") or slots.data_date or (
                    isinstance(window_ref, dict) and window_ref.get("requested_date"))):
                return _finish_error("HBase 网格分时点查必须指定日期。", code="MISSING_SCOPE",
                                     expected_source="hbase", tool_name="hbase_lookup")
            slot_req = slots.slot if slots.slot is not None else extra.get("slot")
            eff_metric = metric or "charge_load_kw"
            if slot_req is None and eff_metric != "charge_load_kw":
                return _finish_error("HBase 网格分时全天曲线仅支持充电负荷（charge_load_kw）。",
                                     code="INVALID_TASK", expected_source="hbase", tool_name="hbase_lookup")
            ltype = "grid_15min"
            hb_params = {
                "lookup_type": "grid_15min",
                "grid_id": scope["grid_id"],
                "date": target_date,
                "require_hbase": require_hbase,
            }
            if slot_req is not None:
                hb_params["slot"] = int(slot_req)
            hb_window = {"date": target_date, **({"slot": int(slot_req)} if slot_req is not None else {})}
            goal = "grid_curve" if slot_req is None else "grid_15min"
        else:
            ltype = str(extra.get("lookup_type") or ("street_daily" if daily else "street_15min"))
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

        semantic_body: dict[str, Any] = {
            "metrics": [{"key": eff_metric, "label": (get_metric(eff_metric).label if get_metric(eff_metric) else eff_metric), "unit": eff_unit}],
            "filters": {**scope, "date": target_date, **({"slot": int(slot_req)} if ltype == "grid_15min" and slot_req is not None else {})},
            "grain": "slot" if ltype in ("street_15min", "grid_15min") else ("grid" if ltype == "grid_latest" else "street"),
            "tables": ["dws_panel" if ltype == "grid_15min" else (
                "ads_grid_heatmap" if ltype == "grid_latest" else (
                    "ads_street_daily" if ltype == "street_daily" else "dws_panel"))],
            "certified": True,
        }
        if ltype == "grid_15min":
            semantic_body["query_spec"] = {
                "date": target_date, "metric": eff_metric, "grid_id": scope["grid_id"],
                **({"slot": int(slot_req), "intent": "aggregate", "group_by": []}
                   if goal == "grid_15min" else {"intent": "time", "group_by": ["slot"]}),
            }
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
            "semantic_summary": semantic_body,
        }

    # No text routing for structured calls. Only the data agent can request generated SQL.
    engine, expected_source = _pick_sql_engine(question, source_hint, extra, tools)
    default_date = slots.data_date or VALID_DATE_MAX
    wants_open_sql = task.get("action") == "submit_read_query"
    locked_keys = extra.get("street_keys")
    if not wants_open_sql:
        if locked_keys:
            if (not metric or slots.threshold is not None or slots.date_range or slots.slot_window or slots.compare_districts
                    or scope.get("grid_id") or scope.get("street")
                    or (scope.get("district") and any(k[0] != scope["district"] for k in locked_keys))):
                return _finish_error("锁定街镇名单与查询范围或指标冲突。", code="INVALID_TASK")
            rule_spec = QuerySpec(
                intent="aggregate", metrics=[metric], group_by=["district", "street"],
                street_keys=locked_keys, date=default_date, slot=slots.slot, limit=len(locked_keys),
            )
            confidence = 1.0
        elif structured:
            try:
                rule_spec, confidence = standard_spec(extra, default_date), 1.0
            except (KeyError, ValueError):
                return _finish_error("标准口径无法完整表达这些条件，请核对指标、分组和筛选范围。", code="INVALID_TASK")
        else:
            rule_spec, confidence = parse_rule_based(question or "查询", slots, default_date=default_date)
            if (
                rule_spec is None
                and extra.get("intent") == "time"
                and extra.get("metric")
                and "top_n" not in extra
                and "direction" not in extra
            ):
                try:
                    rule_spec, confidence = standard_spec(extra, default_date), 1.0
                except (KeyError, ValueError):
                    rule_spec = None
            elif rule_spec:
                try:
                    rule_spec = apply_conditions(rule_spec, extra, slots, original, question)
                except ValueError as exc:
                    return _finish_error(str(exc), code="INVALID_TASK")
        if rule_spec:
            try:
                compiled = compile_queryspec(
                    rule_spec, default_date=default_date,
                    window_summary=engine == "mysql" and configurable.get("window_summary", False),
                )
            except (KeyError, ValueError):
                compiled = None
            if compiled:
                lead_metric = rule_spec.metrics[0] if rule_spec.metrics else (metric or "")
                sem_window = {k: v for k, v in (("date", rule_spec.date), ("slot", rule_spec.slot)) if v is not None}
                if slots.date_range:
                    sem_window["date_range"] = list(slots.date_range)
                if slots.slot_window:
                    sem_window["slot_window"] = list(slots.slot_window)
                certified = confidence >= 0.7 or bool(task.get("query_spec"))
                semantic = _semantic_from_compiled(rule_spec, compiled, certified=certified)
                confirmed = {
                    **scope, **sem_window, "intent": rule_spec.intent,
                    "metric": metric or lead_metric, "group_by": list(rule_spec.group_by),
                    **{k: extra[k] for k in ("op", "threshold", "bounds", "compare_districts", "street_keys", "source") if k in extra},
                }
                if rule_spec.count_of:
                    confirmed["count_of"] = rule_spec.count_of
                if rule_spec.intent == "ranking":
                    confirmed["top_n"] = rule_spec.limit
                    confirmed["direction"] = rule_spec.order.direction
                if structured and slots.date_range and rule_spec.group_by == ["date"]:
                    if extra.get("direction"):
                        confirmed["direction"] = extra["direction"]
                    if extra.get("intent") == "ranking" or extra.get("top_n"):
                        confirmed.update(intent="ranking", top_n=extra.get("top_n", 1),
                                         direction=extra.get("direction", "DESC"))
                elif not structured and slots.date_range and rule_spec.group_by == ["date"]:
                    confirmed["direction"] = extra.get("direction") or (
                        "ASC" if any(c in original + question for c in ("最低", "最小", "最少")) else "DESC"
                    )
                    if re.search(r"只(?:报|给|看|显示|返回|要)[^。，；？]{0,8}(?:最高|最低|最多|最少|最大|最小)", original):
                        confirmed.update(intent="ranking", top_n=1)
                if "车道" in original and "street" in rule_spec.group_by:
                    semantic["correction"] = "业务目录中没有车道维度，已按街镇统计"
                if slots.date_range and not metric:
                    semantic["correction"] = "未指定指标，本次按日充电量比较"
                if rule_spec.measure_filters and rule_spec.intent == "filter":
                    confirmed["threshold_scope"] = rule_spec.threshold_scope
                    if slots.date_range or rule_spec.threshold_scope != "row":
                        semantic["correction"] = {
                            "all_days": "仅统计每天均有有效观测且每天达标的网格",
                            "cumulative": "先按网格汇总区间累计值，再按阈值筛选并计数",
                            "any_slot": "区间内按每个时段筛选并去重统计网格",
                        }.get(rule_spec.threshold_scope, "区间内按每日阈值筛选并去重统计网格")
                if slots.date_range and lead_metric in ("pile_count", "piled_grid_count", "capacity_kw") and "date" not in rule_spec.group_by:
                    semantic["snapshot_date"] = slots.date_range[-1]
                    semantic["correction"] = f"资产按{slots.date_range[-1]}期末快照统计，同一资产只计一次。"
                if compiled.window_summary:
                    semantic["window_summary"] = True
                semantic["query_spec"] = confirmed

                return {
                    "strategy": "semantic" if certified else "fallback",
                    "tool_name": SQL_TOOL_NAME,
                    "params": {"sql": compiled.sql, "params": compiled.params, "limit": 500,
                               "engine": engine, "method": "semantic"},
                    "sql": compiled.sql, "display_sql": compiled.display_sql,
                    "repair_attempts": 0, "error": "", "error_code": "", "out_of_range": False,
                    "goal": "locked_streets" if locked_keys else rule_spec.intent,
                    "slots": slots_dict, "scope": scope, "window": sem_window, "metric": lead_metric,
                    "unit": compiled.unit or _UNIT_BY_METRIC.get(lead_metric, ""),
                    "expected_source": expected_source, "certified": certified,
                    "semantic_summary": semantic,
                }

    if wants_open_sql and any(t in question + original for t in ("总额定功率", "额定总功率")):
        if metric and metric != "capacity_kw":
            return _finish_error("metric 与用户要求的总额定功率不一致。", code="INVALID_TASK")
        metric = slots_dict["metric"] = "capacity_kw"
        unit = "kW"
    if wants_open_sql and extra.get("group_by"):
        slots_dict["group_by"] = extra["group_by"]
    if locked_keys or not wants_open_sql:
        return _finish_error("当前标准口径无法保留全部条件，未执行查询。", code="INVALID_TASK")
    # SQL generation is an explicit agent action, never an implicit compiler fallback.
    allowed_tables = configurable.get("allowed_tables", TABLE_CATALOG)
    candidates = configurable.get("candidate_tables")
    if candidates is None:
        candidates = [m.name for m in retrieve_relevant_tables(question, top_k=6)]
    candidate_tables = [name for name in candidates if name in allowed_tables and name in TABLE_CATALOG]
    if not candidate_tables:
        return _finish_error("本次任务没有可访问的相关数据表。", code="FORBIDDEN_QUERY")
    if callable(configurable.get("decide")):

        return {
            "strategy": "model_sql",
            "tool_name": SQL_TOOL_NAME,
            "params": {"engine": engine, "limit": min(500, max(1, int(settings.nl2sql_max_rows)))},
            "sql": None,
            "display_sql": None,
            "repair_attempts": 0,
            "error": "",
            "error_code": "",
            "out_of_range": False,
            "goal": explicit_goal or "custom",
            "slots": slots_dict,
            "scope": scope,
            "window": {k: extra[k] for k in ("date", "date_range", "slot", "slot_window") if k in extra},
            "metric": metric,
            "unit": unit,
            "expected_source": expected_source,
            "certified": False,
            "candidate_tables": candidate_tables,
            "semantic_summary": {
                "metrics": [{"key": metric, "label": get_metric(metric).label, "unit": unit}] if metric and get_metric(metric) else [],
                "filters": {**scope, **{k: extra[k] for k in ("date", "date_range", "slot", "slot_window") if k in extra}},
                "grain": "custom",
                "tables": candidate_tables,
                "certified": False,
            },
        }

    return _finish_error(
        "当前无法生成受控 SQL，请使用标准指标或稍后重试。",
        code="LLM_UNAVAILABLE",
        expected_source=expected_source,
        tool_name=SQL_TOOL_NAME,
    )


async def _execute_tool_with_budget(
    tool_name: str,
    params: dict[str, Any],
    *,
    tools: dict[str, BaseAgentTool],
    configurable: dict[str, Any],
    summary: str,
) -> dict[str, Any]:
    settings = _resolve_settings(configurable)
    eff_params = dict(params)
    engine = str(eff_params.get("engine") or ENGINES.get(tool_name, "mysql")).lower()
    default_timeout = (
        float(getattr(settings, "hive_query_timeout_sec", 10) or 10) if engine == "hive" else 10.0
    )
    is_sql = is_sql_tool(tool_name)
    budget_cap = sql_timeout(engine, settings, eff_params.get("timeout_s", default_timeout)) if is_sql else 10.0
    remaining = _remaining_seconds(configurable, default_budget=budget_cap)
    if remaining <= 0:
        return {"rows": [], "status": "timeout", "engine": engine, "error": f"{summary}超时。", "elapsed_ms": 0.0}

    budget = min(budget_cap, remaining)
    if is_sql:
        eff_params["timeout_s"] = budget
    tool = resolve_sql_tool(tools) if is_sql else tools.get(tool_name)
    if tool is None:
        return {"rows": [], "status": "unavailable", "engine": engine,
                "error": f"未注册查询工具：{tool_name}", "elapsed_ms": 0.0}

    started = time.perf_counter()
    try:
        async with asyncio.timeout(budget):
            result = await tool.aexecute(eff_params)
    except TimeoutError:
        result = {"rows": [], "status": "timeout", "engine": engine, "error": f"{summary}超时。"}
    except (ValueError, OSError, RuntimeError):
        result = {"rows": [], "status": "unavailable", "engine": engine, "error": "数据源当前不可用，请稍后重试。"}

    if result.get("error"):
        code = {"query_error": "SQL_EXECUTION_ERROR", "timeout": "TIMEOUT"}.get(result.get("status"), "")
        result["error"] = display_error(result["error"], code)

    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
    result.setdefault("elapsed_ms", elapsed_ms)

    ports = configurable.get("ports")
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
    """Generate (or repair) model SQL -> 6-gate AST -> bind_generated_sql -> execute sql_query."""

    tools = _resolve_tools(configurable)
    settings = _resolve_settings(configurable)


    task = state.get("task") or {}
    task_id = str(task.get("task_id") or "query")
    question = str(task.get("question") or "").strip()
    trace_list = list(state.get("trace") or [])
    slots_dict = dict(state.get("slots") or {})
    clean_slots = _clean_slots_for_sql_bind(slots_dict)

    table_metas = [TABLE_CATALOG[name] for name in state["candidate_tables"]]
    system_prompt = _build_model_sql_system_prompt(table_metas)
    max_rows = min(500, max(1, int((state.get("params") or {}).get("limit") or settings.nl2sql_max_rows)))
    engine = str((state.get("params") or {}).get("engine") or "mysql")

    payload = {
        "question": question, "requirements": task.get("requirements") or [],
        "slots": clean_slots, "engine": engine, "max_rows": max_rows,
        "candidate_tables": [m.name for m in table_metas],
        "checks": task.get("checks", []),
    }
    system_prompt += (
        "\nUse candidate schema field names verbatim for grouping and return each grouping field. "
        "Use the confirmed metric key as the aggregate alias. For a requested highest/lowest single group, "
        "ORDER BY that aggregate alias alone and LIMIT 1. Do not substitute a date for an entity attribute."
    )
    if is_repair:
        payload["previous_sql"] = state.get("raw_sql")
        payload["validation_error"] = state.get("error")
        system_prompt += "\n只修正已说明的语法、分组、排序错误，禁止变更目标、范围、口径和授权。"
    budget = configurable.setdefault("sql_budget", {"remaining": settings.chat_sql_budget})
    # The second slot belongs exclusively to a repair of this same invocation.
    if budget["remaining"] <= 0 or bool(budget.get("started")) != is_repair:
        if is_repair:
            return {}
        return {"error": "本轮无可用的模型 SQL 额度。", "error_code": "INVALID_TASK", "rows": []}
    budget["remaining"] -= 1
    budget["started"] = True
    llm_out = await configurable["decide"](system_prompt, payload, "sql_repair" if is_repair else "sql")
    if not isinstance(llm_out, dict) or not isinstance(llm_out.get("sql"), str) or not llm_out["sql"].strip():
        if is_repair and state.get("error"):
            # Preserve the original BIND_REJECTED / SQL_EXECUTION_ERROR rather than masking it with EMPTY_SQL.
            return {"repair_attempts": 1}
        err_msg = "模型未返回有效 SQL"

        return {
            "raw_sql": None,
            "error": err_msg,
            "error_code": "EMPTY_SQL",
            "repair_attempts": 1 if is_repair else int(state.get("repair_attempts") or 0),
            "rows": [],
            "tool_result": {"rows": [], "status": "rejected", "error": err_msg},
        }

    raw_sql = str(llm_out["sql"]).strip()
    explanation = "按已校验的模型 SQL 查询"

    # Gate 1: 6-gate AST guard
    guard = validate_sql_ast(raw_sql, max_limit=max_rows)
    if not guard.allowed or not guard.rewritten_sql:
        reason = guard.reason or "未通过 6 关 AST 只读安全护栏校验"

        return {
            "raw_sql": raw_sql,
            "sql": None,
            "display_sql": None,
            "error": reason,
            "error_code": "AST_REJECTED",
            "repair_attempts": 1 if is_repair else int(state.get("repair_attempts") or 0),
            "rows": [],
            "tool_result": {"rows": [], "status": "rejected", "error": reason},
        }

    if not guard.tables <= set(state["candidate_tables"]):
        return {"error": "模型查询包含本次未授权的物理表。", "error_code": "FORBIDDEN_QUERY", "rows": [],
                "display_sql": None, "tool_result": {"rows": [], "status": "rejected"}}

    # Gate 2: Parameter binding & confirmed filter preservation
    verified: dict[str, Any] = {}
    try:
        bound_sql, bindings = bind_generated_sql(
            guard.rewritten_sql, clean_slots, question + " " + str(task.get("original_question") or ""),
            metadata=verified,
        )
    except (ValueError, TypeError) as exc:
        reason = str(exc)

        return {
            "raw_sql": raw_sql,
            "sql": None,
            "display_sql": None,
            "error": reason,
            "error_code": "BIND_REJECTED",
            "repair_attempts": 1 if is_repair else int(state.get("repair_attempts") or 0),
            "rows": [],
            "tool_result": {"rows": [], "status": "rejected", "error": reason},
        }

    display_sql = _inline_sql_params(bound_sql, bindings) if verified.get("include_ties") else guard.rewritten_sql


    exec_params = {
        "sql": bound_sql,
        "params": bindings,
        "limit": max_rows,
        "engine": engine,
        "method": "model_sql",
    }
    res = await _execute_tool_with_budget(
        SQL_TOOL_NAME,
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
        "tool": SQL_TOOL_NAME,
        "engine": engine,
        "strategy": "llm",
        "status": "ok" if res_status == "ok" else ("empty" if res_status == "empty" else "failed"),
        "elapsed_ms": float(res.get("elapsed_ms") or 0.0),
        "row_count": len(rows),
        "source": str(res.get("source") or "cpw_app"),
        "summary": res.get("error") or f"{explanation}，返回 {len(rows)} 行",
        "sql": display_sql,
        "params": bindings,
    }
    trace_list.append(trace_item)


    sem_summary = dict(state.get("semantic_summary") or {})
    if tables:
        sem_summary["tables"] = tables
    sem_summary["certified"] = False
    if verified.get("group_by"):
        sem_summary["group_by"] = verified["group_by"]
        # The binder has checked outer ORDER BY, direction, LIMIT and no OFFSET.
        # Preserve the requested list size without certifying a top-one extremum.
        if clean_slots.get("top_n") and res_status == "ok":
            sem_summary["requested_top_n"] = clean_slots["top_n"]
    if verified.get("aggregates"):
        sem_summary["aggregates"] = verified["aggregates"]
    if verified.get("include_ties"):
        sem_summary["include_ties"] = True
    if (ranking := verified.get("ranked_by")) and res_status == "ok" and rows:
        if rows[0].get(ranking["field"]) is not None:
            sem_summary["ranked_by"] = ranking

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
    }


async def execute_or_generate_node(state: QueryState, config: dict[str, Any]) -> dict[str, Any]:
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
    tool_name = canonical_tool_name(state.get("tool_name") or SQL_TOOL_NAME)
    params = dict(state.get("params") or {})
    trace_list = list(state.get("trace") or [])
    summary = str(task.get("summary") or task.get("question") or tool_name)

    # Mandatory AST check before executing any SQL through sql_query
    if is_sql_tool(tool_name):
        raw_sql = str(params.get("sql") or "")
        guard = validate_sql_ast(raw_sql, max_limit=int(params.get("limit") or 500))
        if (not guard.allowed or not guard.rewritten_sql
                or not guard.tables <= set(configurable.get("allowed_tables", TABLE_CATALOG))):
            err = guard.reason or "SQL 未通过 6 关 AST 安全护栏校验"

            return {
                "error": err,
                "error_code": "AST_REJECTED",
                "rows": [],
                "tool_result": {"rows": [], "status": "rejected", "error": err},
            }
        params["sql"] = guard.rewritten_sql
        display_sql = _inline_sql_params(guard.rewritten_sql, params.get("params") or {})
    else:
        display_sql = None

    res = await _execute_tool_with_budget(
        tool_name,
        params,
        tools=tools,
        configurable=configurable,
        summary=summary,
    )
    res_status = str(res.get("status") or "unavailable")
    rows = list(res.get("rows") or [])
    engine = str(res.get("engine") or params.get("engine") or ENGINES.get(tool_name, "mysql")).lower()
    expected_source = str(state.get("expected_source") or engine)
    trace_strategy = "template" if (is_sql_tool(tool_name) and strategy != "fallback") else (
        "fallback" if strategy == "fallback" else "lookup"
    )
    if res.get("fallback_used") and res.get("sql"):
        engine, trace_strategy = "mysql", "fallback"
        display_sql = _inline_sql_params(res["sql"], res["params"])
        params = {"params": res["params"]}
    trace_item = {
        "read_id": res.get("read_id"),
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
        "sql": display_sql,
        "params": params.get("params", params),
    }
    trace_list.append(trace_item)

    # Auto-fallback Hive -> MySQL strictly on transport/connection unavailability when Hive was not
    # explicitly requested and MySQL is not excluded. Never downgrade timeout, rejected, or query_error.
    extra_params = task.get("extra_params") if isinstance(task.get("extra_params"), dict) else {}
    excluded_sources = set(task.get("exclude_sources") or [])
    src_hint = str(task.get("source_hint") or "auto").lower()
    source_note = ""
    can_fallback_mysql = (
        is_sql_tool(tool_name)
        and engine == "hive"
        and res_status == "unavailable"
        and res.get("mode") != "mock"
        and not bool(extra_params.get("require_hive"))
        and not task.get("required_source")
        and src_hint == "auto"
        and "mysql" not in excluded_sources
    )
    if can_fallback_mysql:
        fb_params = {**params, "engine": "mysql"}
        fb_res = await _execute_tool_with_budget(
            tool_name,
            fb_params,
            tools=tools,
            configurable=configurable,
            summary=summary,
        )
        fb_status = str(fb_res.get("status") or "unavailable")
        if fb_status in ("ok", "empty"):
            fb_res = {**fb_res, "engine": "mysql", "hive_fallback_used": True}
            res, res_status = fb_res, fb_status
            rows = list(res.get("rows") or [])
            engine = "mysql"
            expected_source = "mysql"
            source_note = "首选 Hive 不可达，已自动回退 MySQL 读取。"
            trace_list.append({
                "step": int(task.get("step") or 1),
                "task_id": task_id,
                "role": "query",
                "attempt": int(task.get("attempt") or 1) + 1,
                "tool": tool_name,
                "engine": "mysql",
                "strategy": "fallback",
                "status": "ok" if res_status == "ok" else "empty",
                "elapsed_ms": float(res.get("elapsed_ms") or 0.0),
                "row_count": len(rows),
                "source": str(res.get("source") or tool_name),
                "summary": f"Hive 不可达，已回退 MySQL 取得 {len(rows)} 行",
                "sql": display_sql,
                "params": fb_params.get("params", fb_params),
            })

    err_code = ""
    if res_status == "query_error":
        err_code = "SQL_EXECUTION_ERROR"
    elif res_status not in ("ok", "empty"):
        err_code = res_status.upper()

    return {
        "display_sql": display_sql,
        "rows": rows,
        "tool_result": res,
        "error": str(res.get("error") or ""),
        "error_code": err_code,
        "error_kind": str(res.get("error_kind") or ""),
        "expected_source": expected_source,
        "actual_source": str(res.get("source") or tool_name),
        "trace": trace_list,
        **({"source_note": source_note} if source_note else {}),
    }


async def repair_if_needed_node(state: QueryState, config: dict[str, Any]) -> dict[str, Any]:
    """Repair only recoverable errors, never permission denials, missing filters or empty data."""
    if state.get("strategy") != "model_sql":
        return {}
    if int(state.get("repair_attempts") or 0) >= 1:
        return {}
    reason = str(state.get("error") or "")
    recoverable = (
        state.get("error_code") == "AST_REJECTED" and reason in {"SQL 词法解析失败", "SQL 语法解析失败"}
        or state.get("error_code") == "BIND_REJECTED" and reason in {
            "模型查询遗漏或修改了已确认的分组", "总额定功率未按建成年份汇总",
            "未按总额定功率排序", "总额定功率的排序方向与原问不符",
            "模型查询遗漏或修改了已确认的排名方向或数量",
        }
    )
    if state.get("error_code") == "SQL_EXECUTION_ERROR":
        recoverable = bool(re.search(r"错误码 (?:1054|1055|1064|1140)）", reason))
    if not recoverable:
        return {}
    configurable = (config or {}).get("configurable") or {}
    if not configurable.get("can_repair", lambda: True)():
        return {}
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
        raise ValueError(
            f"最新完整实时窗口为 {day} {slot_to_time_label(slot)}（第 {slot} 段），"
            "与指定日期不符，不能用历史表替代实时读数。"
        )
    if window.get("requested_slot") is not None and slot != int(window["requested_slot"]):
        raise ValueError(
            f"最新完整实时窗口为 {day} {slot_to_time_label(slot)}（第 {slot} 段），"
            "与指定时段不符，不能用历史表替代实时读数。"
        )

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

    grid_cnt = row.get("grid_count")
    if metric in ("veh_count", "charging_veh_count"):
        key = "observed_vehicle_count" if metric == "veh_count" else "observed_charging_count"
        obs = row.get(key)
        if obs is None and grid_cnt is not None and row.get("missing_vehicle_count") is not None:
            obs = int(grid_cnt) - int(row["missing_vehicle_count"])
    else:
        obs = row.get("observed_count")
    if obs is None or grid_cnt is None or not (0 < int(obs) <= int(grid_cnt)):
        raise ValueError("无法确认已观测的网格数量。")

    stream_state = row.get("stream_state") or ("stale" if row.get("stale") else "running")
    if stream_state == "waiting":
        raise ValueError("等待本次运行的首个完整窗口。")
    stale = stream_state == "stale"
    if stale:
        limitations.append("实时统计已过期（stale），仅显示最后一次观测。")

    window_kind = "fixed_window" if window.get("requested_slot") else "latest_completed"
    window.clear()
    window.update(
        {
            "date": day,
            "slot": slot,
            "window_kind": window_kind,
            "stream_state": stream_state,
            "live_state": row.get("live_state"),
            "finalization": row.get("finalization"),
            "run_id": row.get("run_id"),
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
            "missing_count": int(grid_cnt) - int(obs),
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
    experiment = window.get("experiment") or "rolling"
    if any(r.get("experiment", experiment) != experiment or r.get("placeholder") for r in sanitized):
        raise ValueError("预测记录的实验模式与请求不符，或含占位预测。")
    if ((model == "lightgbm_day_ahead" and experiment != "blind")
            or (model == "lightgbm_rolling" and experiment != "rolling")):
        raise ValueError("预测模型与所选实验不符。")
    window.update(experiment=experiment, model_name=model, batch_id=batch, issued_at=issued)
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


def _validate_grid_curve(
    rows: list[dict[str, Any]],
    window: dict[str, Any],
    scope: dict[str, str],
    coverage: dict[str, Any],
    limitations: list[str],
) -> list[dict[str, Any]]:
    """Validate one grid's 96-slot load curve from HBase cpw:grid_15min."""
    target_date = str(window.get("date") or "")[:10]
    grid_id = str(scope.get("grid_id") or "")
    if not target_date or not grid_id:
        raise ValueError("网格分时曲线缺少日期或网格编号。")
    by_slot: dict[int, dict[str, Any]] = {}
    for row in rows:
        if str(row.get("grid_id") or "") != grid_id or str(row.get("date") or "")[:10] != target_date:
            raise ValueError("网格分时曲线日期或网格编号与请求不一致。")
        raw_slot = row.get("slot")
        if raw_slot is None:
            raise ValueError("网格分时曲线缺少时段编号。")
        slot_num = int(raw_slot)
        if not 1 <= slot_num <= 96 or slot_num in by_slot:
            raise ValueError("网格分时曲线出现重复或无效时段。")
        by_slot[slot_num] = dict(row)
    missing = [n for n in range(1, 97) if by_slot.get(n, {}).get("charge_load_kw") is None]
    if len(missing) == 96:
        raise ValueError("该网格全天负荷均缺测，无法展示曲线。")
    missing_power = sum(r.get("missing_power") == 1 for r in rows)
    unknown_flags = sum(r.get("missing_power") not in (0, 1) for r in rows)
    coverage.update({
        "rows": len(rows), "时段数": len(rows), "图表时段数": 96,
        "无负荷记录的时段": missing, "missing_count": missing_power,
    })
    if missing:
        limitations.append(f"有 {len(missing)} 个时段无负荷记录，已保留空值，未按零填充。")
    if missing_power:
        limitations.append(f"该网格有 {missing_power} 个时段网侧缺测。")
    if unknown_flags:
        limitations.append(f"{unknown_flags} 个时段缺少有效缺测标记，未当作实测。")
    if len(rows) < 96:
        coverage["missing_keys"] = 96 - len(rows)
        limitations.append(f"有 {96 - len(rows)} 个时段未返回对应记录，不能推断为实测缺测。")
    filled: list[dict[str, Any]] = []
    for slot_num in range(1, 97):
        if slot_num in by_slot:
            filled.append(by_slot[slot_num])
        else:
            gap: dict[str, Any] = {"slot": slot_num, "date": target_date, "grid_id": grid_id,
                                   "charge_load_kw": None}
            if scope.get("district"):
                gap["district"] = scope["district"]
            if scope.get("street"):
                gap["street"] = scope["street"]
            filled.append(gap)
    return filled


def _project_window_summary(rows: list[dict], spec: dict, window: dict) -> list[dict]:
    """Validate the joint receipt before projecting the requested operation only."""
    if len(rows) not in (1, 2):
        raise ValueError("时段汇总返回行数不完整。")
    first = rows[0]
    observed = int(first["_observed_windows"])
    start, end = window.get("date_range") or [window.get("date")] * 2
    left, right = window.get("slot_window") or (1, 96)
    for row in rows:
        if (int(row["_observed_windows"]) != observed or row["_total"] != first["_total"]
                or not 1 <= int(row["_ties"]) <= observed or row["reading"] is None
                or not left <= int(row["slot"]) <= right
                or (start and not start <= str(row["date"]) <= end)):
            raise ValueError("时段汇总与请求范围或覆盖证据不一致。")
    high = [r for r in rows if r["_hi"] == 1]
    low = [r for r in rows if r["_lo"] == 1]
    if len(high) != 1 or len(low) != 1 or high[0]["reading"] < low[0]["reading"]:
        raise ValueError("峰谷时段方向或数值无法核实。")
    if ((len(rows) == 1 and int(first["_ties"]) != observed)
            or (len(rows) == 2 and (high[0]["reading"] == low[0]["reading"]
                or len({(r["date"], r["slot"]) for r in rows}) != 2
                or sum(int(r["_ties"]) for r in rows) > observed))):
        raise ValueError("峰谷时段或并列数量与有效时段数不一致。")
    result = {"_observed_windows": observed}
    for key in ("_observed_grid_slots", "_total_grid_slots"):
        if key in first:
            if any(r.get(key) != first[key] for r in rows):
                raise ValueError("峰谷时段的网格样本数不一致。")
            result[key] = first[key]
    if spec["intent"] == "aggregate":
        if first["_total"] is None:
            raise ValueError("没有可核实的累计值。")
        result[spec["metric"]] = first["_total"]
    else:
        winner = {"DESC": high, "ASC": low}[spec["direction"]][0]
        result.update({g: winner[g] for g in spec["group_by"]})
        result.update({spec["metric"]: winner["reading"], "_ties": winner["_ties"]})
    return [result]


def _record_aggregate_coverage(rows: list[dict], window: dict, coverage: dict, limitations: list) -> None:
    """Move compiler-owned counts into the receipt, out of user metric columns."""
    dates = window.get("date_range") or [window.get("date")] * 2
    days = (date.fromisoformat(dates[-1]) - date.fromisoformat(dates[0])).days + 1 if all(dates) else 1
    first, last = window.get("slot_window") or (1, 96)
    span = 1 if window.get("slot") else last - first + 1
    if any("_observed_grid_slots" in r or "_total_grid_slots" in r for r in rows):
        observed = total = 0
        for row in rows:
            valid, count = int(row.pop("_observed_grid_slots")), int(row.pop("_total_grid_slots"))
            if not 0 <= valid <= count:
                raise ValueError("车流有效样本数与网格时段数不符。")
            observed += valid
            total += count
        coverage.update(observed_grid_slots=observed, total_grid_slots=total)
        if observed < total:
            limitations.append("车流仅统计有效观测，缺测格窗未按零计算。")
    ties = [int(row.pop("_ties")) for row in rows if "_ties" in row]
    if ties:
        coverage["tie_count"] = ties[0]
        if ties[0] > 1:
            limitations.append(f"首位有 {ties[0]} 个时段并列，按日期和时段先后展示。")
    for key, expected, label in (("windows", days * span, "时段"), ("days", days, "日期")):
        field = "_observed_" + key
        values = [int(row.pop(field)) for row in rows if field in row]
        if not values:
            continue
        if max(values) > expected or min(values) < 0:
            raise ValueError("查询覆盖数量超过了所选日期或时段范围。")
        coverage["observed_" + key] = min(values)
        coverage["expected_" + key] = expected
        if min(values) < expected:
            raise ValueError(f"仅有 {min(values)}/{expected} 个有效{label}，无法核实完整区间的统计结果。")


def inspect_coverage_node(state: QueryState, config: dict[str, Any]) -> dict[str, Any]:
    """Node 4: Unified coverage inspection & standardized EvidenceRecord construction."""
    task = _as_dict(state.get("task"))
    task_id = str(task.get("task_id") or "query")
    turn_id = str(state.get("turn_id") or "turn")
    question = str(task.get("question") or "").strip()
    strategy = str(state.get("strategy") or "fallback")
    tool_name = canonical_tool_name(state.get("tool_name") or SQL_TOOL_NAME)
    goal = str(state.get("goal") or "")
    scope = _as_dict(state.get("scope"))
    window = _as_dict(state.get("window"))
    params = _as_dict(state.get("params"))
    slots = _as_dict(state.get("slots"))
    metric = str(state.get("metric") or "")
    unit = str(state.get("unit") or "")
    expected_source = str(state.get("expected_source") or ENGINES.get(tool_name, "mysql"))
    display_sql = state.get("display_sql") or state.get("sql")
    res = _as_dict(state.get("tool_result"))
    rows = list(state.get("rows") or [])
    trace_list = list(state.get("trace") or [])
    semantic_summary = _as_dict(state.get("semantic_summary"))
    certified = bool(state.get("certified", False))

    limitations: list[str] = []
    if strategy == "fallback" and not state.get("error"):
        limitations.append("当前按本地标准口径降级执行，存在未确认条件。")
    if strategy == "model_sql" and state.get("repair_attempts") and not state.get("error"):
        limitations.append("模型 SQL 经 1 次自动修复后通过安全护栏与执行校验。")
    if state.get("source_note") and str(state["source_note"]) not in limitations:
        limitations.append(str(state["source_note"]))

    coverage: dict[str, Any] = {"rows": len(rows)}
    if res.get("stream_state"):
        window.update(stream_state=res["stream_state"], run_id=res.get("run_id"),
                      stale=res["stream_state"] == "stale")
    error = str(state.get("error") or res.get("error") or "")
    error_code = str(state.get("error_code") or "")
    error_kind = str(state.get("error_kind") or res.get("error_kind") or "")
    if res.get("source_note") and str(res["source_note"]) not in limitations:
        limitations.append(str(res["source_note"]))

    # Determine baseline status
    if state.get("out_of_range"):
        status = "out_of_range"
    elif error_code in ("INVALID_TASK", "FORBIDDEN_QUERY", "SCOPE_MISMATCH", "MISSING_SCOPE", "AST_REJECTED", "BIND_REJECTED", "EMPTY_SQL", "SQL_EXECUTION_ERROR"):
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

    if status == "empty" and semantic_summary.get("window_summary"):
        status, error_code = "insufficient", "INVALID_RESULT"
        error = "所选区间没有有效时段，无法核实汇总和峰谷。"
        coverage["observed_windows"] = 0

    # Coverage checks apply identically on every retrieval path.
    if status == "ok" and rows:
        try:
            # 1. Truncation check (<= 500 rows)
            if res.get("truncated") or len(rows) > 500:
                raise ValueError("数据被截断或达到 500 行上限，不能用前 500 行推断总体，请缩小范围后重试。")
            if semantic_summary.get("query_spec"):
                rows = [dict(row) for row in rows]
                if semantic_summary.get("window_summary"):
                    coverage["read_rows"] = len(rows)
                    rows = _project_window_summary(rows, semantic_summary["query_spec"], window)
                    coverage["rows"] = len(rows)
                _record_aggregate_coverage(rows, window, coverage, limitations)
            if semantic_summary.get("include_ties"):
                rows = [dict(row) for row in rows]
                totals = {int(row.pop("_ties", 0)) for row in rows}
                if totals != {len(rows)}:
                    raise ValueError("并列年份超出返回上限或记录不完整，无法核实完整结果。")
                coverage["tie_count"] = len(rows)
                if len(rows) > 1:
                    limitations.append(f"共有 {len(rows)} 个建设年份并列，按年份先后展示。")

            # 2. All-NULL single-row aggregate cleanup (never treat NULL as 0)
            point = semantic_summary.get("query_spec") or {}
            missing_point = (point.get("slot") is not None and point.get("intent") == "aggregate"
                             and len(rows) == 1 and metric in rows[0] and rows[0][metric] is None)
            if strategy in ("semantic", "model_sql", "fallback") and (
                missing_point or all(all(v is None for v in row.values()) for row in rows)
            ):
                if missing_point and strategy == "semantic" and certified:
                    coverage["missing_point"] = True
                rows = []
                status = "empty"
                limitations.append("该范围没有有效测量值，未按零计算。")
            else:
                # 3. Scope consistency check (unless multi-district comparison)
                is_multi_cmp = len(slots.get("compare_districts") or []) >= 2
                if scope and not is_multi_cmp:
                    strict_scope = goal in ("latest", "forecast", "curve", "grid_latest", "street_daily",
                                            "grid_curve", "grid_15min")
                    for row in rows:
                        for key, expected_val in scope.items():
                            if strict_scope or key in row:
                                if row.get(key) is not None and str(row.get(key)) != str(expected_val):
                                    raise ValueError("返回数据的地区或网格与请求范围不一致，已停止展示。")

                # 4. Goal-specific strict inspections
                if goal in ("fault_actual", "fault_baseline", "fault_slots"):
                    first, last = window["slot_window"]
                    if [_safe_int(r.get("slot")) for r in rows] != list(range(first, last + 1)):
                        raise ValueError("请求时段的数据不完整或重复，无法按相同时间段比较。")
                    if goal == "fault_baseline" and any(
                        _safe_int(r.get("baseline_days")) != window["baseline_days"] for r in rows
                    ):
                        raise ValueError("部分时段缺少完整的历史基准日，未按较少天数计算同期均值。")
                    if any(r.get(metric) is None for r in rows):
                        raise ValueError("部分时段没有有效观测值，未将缺测视作零负荷。")
                    coverage["slot_window"] = window["slot_window"]
                confirmed = semantic_summary.get("query_spec") or {}
                if confirmed.get("intent") == "time" and confirmed.get("group_by") in (["date", "slot"], ["slot"]):
                    first, last = window.get("slot_window", [1, 96])
                    start, end = map(date.fromisoformat, window.get("date_range") or [window.get("date")] * 2)
                    expected = {((start + timedelta(days=i)).isoformat(), n)
                                for i in range((end - start).days + 1) for n in range(first, last + 1)}
                    keys = [(str(r.get("date", window.get("date")))[:10], int(r["slot"])) for r in rows]
                    if set(keys) - expected or keys != sorted(set(keys)):
                        raise ValueError("返回的时段超出请求范围、重复或未按时间排列。")
                    observed = {k for k, r in zip(keys, rows) if r.get(metric) is not None}
                    coverage.update(expected_rows=len(expected), observed_rows=len(observed))
                    if metric == "charge_load_kw" and any("missing_count" in r for r in rows):
                        if any(not 0 <= int(r["missing_count"]) <= int(r["grid_count"]) for r in rows):
                            raise ValueError("网格缺测数量与时段覆盖数不一致。")
                        coverage["missing_count"] = sum(int(r["missing_count"]) for r in rows)
                        if coverage["missing_count"]:
                            limitations.append(f"区间内有 {coverage['missing_count']} 条网格缺测，分时负荷仅汇总有效记录。")
                    if not observed:
                        raise ValueError("全部请求时段均缺测，无法核实结果。")
                    if len(observed) < len(expected):
                        limitations.append(f"有 {len(expected) - len(observed)} 个时段缺少有效记录，仅能比较已观测时段。")
                if confirmed.get("group_by") == ["date"] and window.get("date_range"):
                    start, end = map(date.fromisoformat, window["date_range"])
                    expected_days = {(start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1)}
                    observed_days = [str(row.get("date") or "")[:10] for row in rows]
                    if set(observed_days) - expected_days or observed_days != sorted(set(observed_days)):
                        raise ValueError("日期超出请求区间、重复或未按时间排列。")
                    rows = [row for row in rows if row.get(metric) is not None]
                    missing = sorted(expected_days - {str(row["date"])[:10] for row in rows})
                    coverage["missing_dates"] = missing
                    if missing:
                        limitations.append(f"缺少 {', '.join(missing)} 的有效记录，仅比较已观测日期。")
                    if not rows:
                        status = "empty"
                    elif confirmed.get("intent") == "ranking":
                        # Check the whole interval before selecting a single date,
                        # comparing original values, never their display rounding.
                        rows = sorted(rows, key=lambda r: float(r[metric]),
                                      reverse=confirmed["direction"] == "DESC")[:confirmed["top_n"]]
                if confirmed.get("intent") == "ranking":
                    top_n = confirmed["top_n"]
                    key_fields = confirmed.get("group_by") or []
                    if len(rows) > top_n or any(row.get(metric) is None for row in rows):
                        raise ValueError("排名数量超出请求或指标缺失。")
                    keys = [tuple(r.get(k) for k in key_fields) for r in rows]
                    if len(set(keys)) != len(keys) or any(None in key for key in keys):
                        raise ValueError("排名对象重复或缺少分组键。")
                    values = [float(row[metric]) for row in rows]
                    if not all(map(math.isfinite, values)) or values != sorted(values, reverse=confirmed["direction"] == "DESC"):
                        raise ValueError("返回的排名顺序或数值无法核实。")
                    if len(rows) < top_n:
                        limitations.append(f"请求前 {top_n} 名，实际只有 {len(rows)} 个对象有记录。")
                if is_multi_cmp:
                    districts = slots["compare_districts"]
                    if len({r.get("district") for r in rows}) != len(rows):
                        raise ValueError("比较名单出现重复地区。")
                    if any(r.get("district") not in districts for r in rows):
                        raise ValueError("返回了对比名单以外的地区。")
                    if {r["district"] for r in rows} != set(districts):
                        limitations.append("部分指定地区没有记录，无法完成全部比较。")
                    rows.sort(key=lambda r: districts.index(r["district"]))
                if goal == "latest":
                    rows, unit = _validate_realtime_completed(rows, window, metric, coverage, limitations)
                elif goal in ("history", "details"):
                    rows = _validate_multi_day_history(
                        rows, window, params, metric, goal == "details", coverage
                    )
                    # Equality of counts alone cannot prove equality of sets. A
                    # controlled fixture can attest that it built the same keys.
                    if (goal == "history" and res.get("mode") == "mock" and res.get("verified_same_keys") is True
                            and len(set(coverage["observed_by_day"].values())) == 1):
                        coverage["verified_same_keys"] = True
                elif goal == "forecast":
                    rows = _validate_published_forecast(rows, window, res, coverage)
                elif goal == "curve":
                    rows = _validate_street_curve(rows, window, scope, coverage, limitations)
                    if res.get("fallback_used"):
                        limitations.append("HBase 未启用，已回退至 MySQL 读取。")
                elif goal == "grid_curve":
                    rows = _validate_grid_curve(rows, window, scope, coverage, limitations)
                    if res.get("fallback_used"):
                        limitations.append("HBase 网格分时不可用，已回退至 MySQL 读取。")
                elif goal in ("grid_latest", "street_daily", "grid_15min"):
                    target_date = str(window.get("date") or "")[:10]
                    if goal == "grid_15min":
                        slot_req = window.get("slot")
                        if (len(rows) != 1 or not rows[0].get("grid_id")
                                or str(rows[0].get("grid_id")) != str(scope.get("grid_id") or "")
                                or str(rows[0].get("date") or "")[:10] != target_date
                                or (slot_req is not None and int(rows[0].get("slot") or 0) != int(slot_req))):
                            raise ValueError("HBase 网格点查的日期、时段或网格编号与请求不一致。")
                        flag = GRID_QUALITY_FLAGS.get(metric)
                        if flag and rows[0].get(flag) not in (0, 1):
                            raise ValueError("该网格时段的缺测标记无效，无法核实观测值。")
                        if metric in TRAFFIC_METRICS:
                            coverage.update(observed_grid_slots=int(rows[0].get(metric) is not None), total_grid_slots=1)
                        if rows[0].get(metric) is None:
                            coverage["missing_point"] = True
                            coverage.update(grid_count=1, observed_count=0, missing_count=1)
                            rows = []
                            status = "empty"
                            limitations.append("该范围没有有效测量值，未按零计算。")
                        else:
                            coverage.update(grid_count=1, observed_count=1, missing_count=0)
                    elif target_date and any(r.get("date") and str(r["date"])[:10] != target_date for r in rows):
                        raise ValueError("点查日期与请求不一致。")
                    if res.get("fallback_used"):
                        limitations.append("HBase 未启用，已回退至 MySQL 读取。")
                elif goal == "locked_streets":
                    expected_keys = [
                        (str(pair[0]), str(pair[1]))
                        for pair in ((semantic_summary.get("query_spec") or {}).get("street_keys") or [])
                        if isinstance(pair, (list, tuple)) and len(pair) == 2
                    ]
                    if expected_keys:
                        actual = [(r.get("district"), r.get("street")) for r in rows]
                        if len(set(actual)) != len(actual) or set(actual) - set(expected_keys):
                            raise ValueError("返回名单中有重复或不属于原榜的街道。")
                        by_key = dict(zip(actual, rows, strict=True))
                        missing = [index for index, key in enumerate(expected_keys, 1)
                                   if by_key.get(key, {}).get(metric) is None]
                        rows = [by_key.get((district, street), {"district": district, "street": street, metric: None})
                                for district, street in expected_keys]
                        coverage.update(expected_rows=len(expected_keys), observed_rows=len(rows) - len(missing),
                                        missing_positions=missing)
                        if missing:
                            limitations.append(
                                f"原名单第 {', '.join(map(str, missing))} 项缺少有效读数，保留原位，未按零计算。"
                            )
                elif goal.startswith("forecast_"):
                    if res.get("placeholder") or res.get("baseline_note"):
                        limitations.append(str(res.get("baseline_note") or "占位预测/基线结果，不作为正式预警依据。"))
                    if goal in ("forecast_series", "forecast_overview") and rows:
                        r0 = rows[0]
                        model_name = r0.get("model_name") or res.get("model_name")
                        exp_mode = r0.get("experiment") or window.get("experiment") or "rolling"
                        if (exp_mode != window.get("experiment", exp_mode)
                                or (model_name == "lightgbm_day_ahead" and exp_mode != "blind")
                                or (model_name == "lightgbm_rolling" and exp_mode != "rolling")
                                or any(r.get("experiment", exp_mode) != exp_mode
                                       or r.get("model_name", model_name) != model_name
                                       or r.get("batch_id") != r0.get("batch_id") for r in rows)):
                            raise ValueError("预测实验、模型或批次与请求不一致。")
                        window.update(experiment=exp_mode, model_name=model_name, batch_id=r0.get("batch_id"))
                        if goal == "forecast_series":
                            expected = [window["slot"]] if window.get("slot") else list(range(1, 97))
                            seen = [r.get("slot") for r in rows]
                            if (any(s not in expected for s in seen) or seen != sorted(set(seen))
                                    or any(str(r.get("date") or window["date"])[:10] != window["date"] for r in rows)):
                                raise ValueError("预测时段超出指定范围或存在重复。")
                            if seen != expected:
                                coverage["missing_slots"] = sorted(set(expected) - set(seen))
                                limitations.append(f"仅取得 {len(seen)}/{len(expected)} 个预测时段，缺少的时段未计为零。")
                            window["target_slots"] = seen
                            for r in rows:
                                if r.get("valid_count") is not None and r.get("expected_count") is not None:
                                    if not 0 <= r["valid_count"] <= r["expected_count"]:
                                        raise ValueError("预测配对网格数超出该范围的网格总数。")
                                    if r["valid_count"] == 0 and (r.get("actual_kw") is not None
                                                                 or r.get("error_kw") is not None):
                                        raise ValueError("没有配对网格，不能计算实测偏差。")
                                    if r["valid_count"] and r.get("paired_predicted_kw") is not None and (
                                            r["paired_predicted_kw"] != r.get("predicted_kw")):
                                        raise ValueError("配对预测与全量预测口径不一致。")
                        if model_name:
                            coverage["model_name"] = str(model_name)
                        coverage["experiment"] = str(exp_mode)
                        vc, ec = r0.get("valid_count"), r0.get("expected_count")
                        if len(rows) > 1 and all(type(r.get("valid_count")) is int
                                                 and type(r.get("expected_count")) is int for r in rows):
                            paired = sum(r["valid_count"] for r in rows)
                            total = sum(r["expected_count"] for r in rows)
                            coverage.update(aggregation="paired_grid_slots", valid_count=paired,
                                            expected_count=total)
                            if paired < total:
                                limitations.append(f"逐窗合计 {paired:,}/{total:,} 个配对网格时段，误差仅按有效配对计算。")
                        if len(rows) == 1 and isinstance(vc, int) and isinstance(ec, int) and ec > 0:
                            coverage["valid_count"] = vc
                            coverage["expected_count"] = ec
                            coverage.update(aggregation="paired_grids" if vc else "forecast_only",
                                            paired_grids=vc, expected_grids=ec,
                                            paired_kw=r0.get("paired_predicted_kw") if vc else None,
                                            full_total_kw=r0.get("forecast_total_kw"))
                            if vc < ec:
                                tot = r0.get("forecast_total_kw")
                                tot_note = f"（全网格预测合计 {tot:,.2f} kW）" if isinstance(tot, (int, float)) else ""
                                limitations.append(
                                    f"模型 {model_name or exp_mode}：预测与实测对比仅统计 {vc:,}/{ec:,} 个配对有实测网格{tot_note}。"
                                )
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

    if status == "empty" and not rows and goal in {"grid_curve", "grid_15min"} and not coverage.get("missing_point"):
        coverage["missing_key"] = True
        error = "未查到对应网格的分时记录，无法确认该范围是否已装载。"
    if status == "empty" and not error:
        error = {
            "forecast": "目标时段尚未发布预测，无法判断过载或排队风险。",
            "latest": ("指定实时窗口尚未到达或没有有效记录，未改查历史。"
                       if window.get("requested_slot") else "等待数据，尚无已完成的实时窗口。"),
            "history": "历史同期没有返回观测记录。",
            "details": "没有可复核的网格明细。",
            "grid_15min": "该网格时段没有有效读数，未按零计算。",
        }.get(goal, "该范围没有返回记录。")

    if status != "ok":
        rows = []

    actual_source = str(res.get("source") or state.get("actual_source") or "未执行")
    mode = str(res.get("mode") or ("placeholder" if res.get("placeholder") else "real"))
    if metric.removeprefix("avg_") in TRAFFIC_METRICS:
        tables = set(semantic_summary.get("tables") or [])
        if tables & {"dws_panel", "rt_grid_15min"}:
            note = "按所选范围内的有桩网格统计" if scope else "统计范围为全市有桩网格"
            semantic_summary.update(
                population_scope="piled_grids",
                population_note=note + ("。" if mode == "mock" else "（全市共 5,000 格）。"),
            )
        elif "ads_grid_heatmap" in tables:
            semantic_summary.update(
                population_scope="all_grids",
                population_note="采用全网格日快照口径。" if mode == "mock" else "采用全市 28,110 网格日快照口径。",
            )
    data_time = res.get("data_time") or window.get("date") or slots.get("data_date")
    if res.get("hive_fallback_used"):
        limitations.append("Hive 当前不可达，已自动回退至 MySQL 读取。")
    raw_engine = res.get("engine") or (trace_list[-1].get("engine") if trace_list else None) or (
        expected_source if actual_source != "未执行" else None
    )
    actual_engine = str(raw_engine).lower() if str(raw_engine or "").lower() in {
        "mysql", "hive", "hbase", "realtime", "forecast",
    } else None

    if trace_list:
        final_trace = dict(trace_list[-1])
        final_trace["status"] = "skipped" if status == "out_of_range" else (status if status in ("ok", "empty") else "failed")
        if actual_engine and not final_trace.get("engine"):
            final_trace["engine"] = actual_engine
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
            "engine": actual_engine,
            "strategy": "llm" if strategy == "model_sql" else ("fallback" if strategy == "fallback" else ("template" if is_sql_tool(tool_name) else "lookup")),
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
        "required_source": task.get("required_source"),
        "actual_source": actual_source,
        "engine": actual_engine,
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
        "error_kind": error_kind,
        "limitations": limitations,
        "rows": rows,
        "data_time": str(data_time) if data_time is not None else None,
        "semantic": semantic_summary,
        "trace": final_trace,
        "traces": trace_list,
        "method": task.get("action") or tool_name,
    }


    return {
        "rows": rows,
        "error": error,
        "error_code": error_code,
        "error_kind": error_kind,
        "unit": unit,
        "window": window,
        "semantic_summary": semantic_summary,
        "evidence": evidence,
        "trace": trace_list,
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
    window = {"date": target_date}
    if explicit_goal in FAULT_GOALS:
        slot_from, slot_to = extra["slot_window"]
        base_start, base_end = extra["baseline_start"], extra["baseline_end"]
        days = (date.fromisoformat(base_end) - date.fromisoformat(base_start)).days + 1
        window.update(slot_window=[slot_from, slot_to], baseline_start=base_start,
                      baseline_end=base_end, baseline_days=days)

    sql = ""
    params: dict[str, Any] = {}
    limit = 500
    metric = ""
    unit = ""
    tables: list[str] = ["dws_panel"]
    grain = "slot"

    if explicit_goal == "fault_actual":
        sql = (
            "SELECT slot, SUM(CASE WHEN missing_power = 0 THEN charge_load_kw END) AS charge_load_kw "
            "FROM dws_panel WHERE date = :p1 AND slot BETWEEN :p2 AND :p3 "
            "GROUP BY slot ORDER BY slot ASC LIMIT 100"
        )
        params = {"p1": target_date, "p2": slot_from, "p3": slot_to}
        metric, unit, tables = "charge_load_kw", "kW", ["dws_panel"]
    elif explicit_goal == "fault_baseline":
        sql = (
            "SELECT sub.slot AS slot, AVG(sub.slot_load_kw) AS baseline_load_kw, "
            "COUNT(sub.slot_load_kw) AS baseline_days "
            "FROM (SELECT p.date AS date, p.slot AS slot, "
            "SUM(CASE WHEN p.missing_power = 0 THEN p.charge_load_kw END) AS slot_load_kw "
            "FROM dws_panel AS p WHERE p.date BETWEEN :p1 AND :p2 AND p.slot BETWEEN :p3 AND :p4 "
            "GROUP BY p.date, p.slot) AS sub "
            "GROUP BY sub.slot ORDER BY sub.slot ASC LIMIT 100"
        )
        params = {"p1": base_start, "p2": base_end, "p3": slot_from, "p4": slot_to}
        metric, unit, tables = "baseline_load_kw", "kW", ["dws_panel"]
    elif explicit_goal == "fault_slots":
        # Only the published incident has a matching all-grid numerator.
        audit = ""
        params = {"p1": target_date, "p2": slot_from, "p3": slot_to}
        tables = ["dws_panel", "dim_grid"]
        if target_date == "2026-09-07" and (slot_from, slot_to) == (69, 80):
            audit = (
                ", (SELECT numerator FROM ads_quality WHERE date = :p1 AND metric_key = :p4) AS full_missing_count"
                ", (SELECT denominator FROM ads_quality WHERE date = :p1 AND metric_key = :p4) AS full_positions"
            )
            params["p4"] = "outage_missing_rate_all_observed"
            tables.append("ads_quality")
        sql = (
            "SELECT slot, SUM(CASE WHEN missing_power = 0 AND charge_load_kw IS NOT NULL THEN 0 ELSE 1 END) "
            "AS missing_power_count, COUNT(*) AS total_grid_slots, "
            f"(SELECT COUNT(*) FROM dim_grid) AS full_grid_count{audit} "
            "FROM dws_panel WHERE date = :p1 AND slot BETWEEN :p2 AND :p3 "
            "GROUP BY slot ORDER BY slot ASC LIMIT 100"
        )
        metric, unit = "missing_power_count", "条"
    elif explicit_goal == "fault_districts":
        sql = (
            "SELECT g.district AS district, "
            "SUM(CASE WHEN p.date = :p1 AND p.missing_power = 0 THEN p.charge_load_kw END) / :p6 AS actual_window_load_kw, "
            "SUM(CASE WHEN p.date BETWEEN :p2 AND :p3 AND p.missing_power = 0 THEN p.charge_load_kw END) "
            "/ :p7 AS baseline_window_load_kw, "
            "SUM(CASE WHEN p.date = :p1 AND (p.missing_power = 1 OR p.charge_load_kw IS NULL "
            "OR p.missing_power IS NULL) THEN 1 ELSE 0 END) AS missing_power_count "
            "FROM dws_panel AS p JOIN dim_grid AS g ON p.grid_id = g.grid_id "
            "WHERE p.date BETWEEN :p2 AND :p1 AND p.slot BETWEEN :p4 AND :p5 "
            "GROUP BY g.district ORDER BY missing_power_count DESC LIMIT 50"
        )
        count = slot_to - slot_from + 1
        params = {"p1": target_date, "p2": base_start, "p3": base_end, "p4": slot_from, "p5": slot_to,
                  "p6": count, "p7": count * days}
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
    elif explicit_goal in ("gap_top", "gap_idle", "gap_energy"):
        top_n = extra.get("top_n", 10)
        idle = explicit_goal == "gap_idle"
        energy = explicit_goal == "gap_energy"
        params = {"p1": target_date}
        predicates = ["gap.date = :p1"]
        for key in ("district", "street"):
            if scope.get(key):
                name = f"p{len(params) + 1}"
                params[name] = scope[key]
                predicates.append(f"g.{key} = :{name}")
        fields = "gap.gap_score, gap.idle_score, gap.demand_score, gap.supply_score, gap.pressure_score"
        join = ""
        order = "gap.gap_score DESC"
        limit, metric, unit, tables, grain = 500, "gap_score", "score", ["ads_grid_gap", "dim_grid"], "grid"
        if idle:
            fields = "gap.idle_score, h.pile_count, h.load_ratio"
            join = "JOIN ads_grid_heatmap AS h ON gap.grid_id = h.grid_id AND gap.date = h.date "
            predicates += ["h.pile_count > 0", "h.load_ratio IS NOT NULL"]
            order = "gap.idle_score DESC, h.pile_count DESC"
            metric = "idle_score"
            tables.append("ads_grid_heatmap")
        grid_table = "ads_grid_gap"
        if energy:
            grid_table = "ads_grid_heatmap"
            fields = "gap.pile_count, gap.energy_kwh"
            predicates += ["gap.pile_count > 0", "gap.energy_kwh IS NOT NULL"]
            order = "gap.energy_kwh DESC"
            metric, unit, tables = "energy_kwh", "kWh", [grid_table, "dim_grid"]
        sql = (
            f"SELECT gap.grid_id, g.district, g.street, {fields} "
            f"FROM {grid_table} AS gap JOIN dim_grid AS g ON gap.grid_id = g.grid_id "
            f"{join}WHERE {' AND '.join(predicates)} ORDER BY {order}, gap.grid_id ASC LIMIT {top_n}"
        )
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

    else:
        return None

    display_sql = _inline_sql_params(sql, params)
    return {
        "strategy": "tool_lookup",
        "tool_name": SQL_TOOL_NAME,
        "params": {"sql": sql, "params": params, "limit": limit, "engine": engine, "method": "template"},
        "sql": sql,
        "display_sql": display_sql,
        "repair_attempts": 0,
        "error": "",
        "error_code": "",
        "out_of_range": False,
        "goal": explicit_goal,
        "window": window,
        "metric": metric,
        "unit": unit,
        "expected_source": expected_source,
        "certified": True,
        "semantic_summary": {
            "metrics": [{"key": metric, "label": metric, "formula": explicit_goal, "unit": unit}],
            "filters": {**scope, **window},
            "grain": grain,
            "tables": tables,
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
