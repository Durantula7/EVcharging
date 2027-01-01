"""Read-only execution primitives shared by controlled business tools and the data agent."""

from __future__ import annotations

import asyncio
import re
import time
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta
from itertools import groupby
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
from app.agents.analysis.operators._common import safe_float
from app.agents.analysis.windows import compute_next_windows
from app.agents.query.conditions import (
    FAULT_GOALS, OutsideCoverage, apply_conditions, bind_direct_task, reconcile, standard_spec,
)
from app.agents.query.errors import display_error
from app.agents.query.access_paths import resolve_access_path, validate_hbase_result
from app.agents.query.routing import begin_inflight, describe_route, end_inflight, record_latency, route
from app.agents.query.sql import bind_generated_sql, transpile_sql
from app.agents.query.state import EvidenceRecord, QueryState, QueryTaskInput
from app.agents.runtime.execution import sql_timeout
from app.agents.runtime.observability import clean_thought, compact_route
from app.agents.semantic.catalog import TABLE_CATALOG
from app.agents.semantic.compiler import compile_queryspec
from app.agents.semantic.dimensions import SHANGHAI_DISTRICTS, get_default_street_cache
from app.agents.semantic.dsl import QuerySpec
from app.agents.semantic.metrics import METRIC_REGISTRY, TRAFFIC_METRICS, get_metric
from app.agents.semantic.parser import parse_rule_based
from app.agents.settings import AgentSettings, get_agent_settings
from app.agents.tools import (
    BaseAgentTool,
    SQL_TOOL_NAME,
    build_default_tool_registry,
)
from app.schemas.common import SHANGHAI_TZ
from app.data_sources.hbase_repo import GRID_QUALITY_FLAGS

ENGINES: dict[str, str] = {
    "realtime_stats": "realtime",
    "forecast_lookup": "forecast",
    "sql_query": "mysql",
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


def _history_metric(key: str, label: str, unit: str, flag: str) -> _HistoryMetricSpec:
    """Only the static catalog below supplies SQL identifiers."""
    field = "charge_load_kw" if key in ("energy_kwh", "avg_charge_load_kw", "load_ratio") else key
    valid = f"p.{flag} = 0 AND p.{field} IS NOT NULL"
    aggregate = "AVG" if key == "avg_charge_load_kw" else "SUM"
    total = f"{aggregate}(CASE WHEN {valid} THEN p.{field} END)"
    summary = f"{total} AS {key}"
    value = f"p.{field}" if field == key else f"p.{field} AS {key}"
    formula = f"{aggregate}({field}) WHERE {flag} = 0"
    if key == "energy_kwh":
        summary = f"{total} * 0.25 AS energy_kwh, {total} AS charge_load_kw"
        value = f"CASE WHEN {valid} THEN p.charge_load_kw * 0.25 END AS energy_kwh, p.charge_load_kw"
        formula = "SUM(charge_load_kw) * 0.25 WHERE missing_power = 0"
    elif key == "load_ratio":
        # Only positive-capacity pairs contribute to the ratio. Preserve raw sums separately.
        capacity = f"SUM(CASE WHEN {valid} THEN p.capacity_kw END)"
        valid += " AND p.capacity_kw > 0"
        summary = (f"SUM(CASE WHEN {valid} THEN p.charge_load_kw END) / "
                   f"NULLIF(SUM(CASE WHEN {valid} THEN p.capacity_kw END), 0) AS load_ratio, "
                   f"{total} AS charge_load_kw, {capacity} AS capacity_kw")
        value = (f"CASE WHEN {valid} THEN p.charge_load_kw / NULLIF(p.capacity_kw, 0) END AS load_ratio, "
                 "p.charge_load_kw, p.capacity_kw")
        formula = "SUM(charge_load_kw) / NULLIF(SUM(capacity_kw), 0)"
    return _HistoryMetricSpec(key, label, unit, flag, valid, summary, f"p.grid_id, {value}, p.{flag}", formula)


_HISTORY_METRICS = {m.key: m for m in (
    _history_metric("charge_load_kw", "充电负荷", "kW", "missing_power"),
    _history_metric("energy_kwh", "充电量", "kWh", "missing_power"),
    _history_metric("veh_count", "车流量", "辆", "missing_vehicle"),
    _history_metric("charging_veh_count", "充电车辆数", "辆", "missing_vehicle"),
    _history_metric("load_ratio", "负载率", "ratio", "missing_power"),
    _history_metric("avg_charge_load_kw", "平均充电负荷", "kW", "missing_power"),
    _history_metric("station_load_kw", "场站充电负荷", "kW", "missing_power"),
    _history_metric("pv_gen_kw", "光伏出力", "kW", "missing_power"),
    _history_metric("pile_occupied", "占用桩数", "根", "missing_pile"),
)}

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


def _normalize_metric_key(raw: Any) -> str | None:
    text = str(raw or "").strip()
    key = text.lower()
    if key in {"rated_power_kw", "total_rated_power_kw", "total_power_kw"}:
        return "capacity_kw"
    if key in {"load_rate", "loadratio", "utilization_rate", "load_percentage"}:
        return "load_ratio"
    if key in _UNIT_BY_METRIC:
        return key
    for entry in (*METRIC_REGISTRY.values(), *_HISTORY_METRICS.values()):
        if entry.label == text:
            return entry.key
    key = extract_slots(text).metric if text else None
    return key if key in _UNIT_BY_METRIC else None


def _as_dict(raw: Any) -> dict[str, Any]:
    return dict(raw) if isinstance(raw, dict) else {}


def _safe_int(value):
    number = safe_float(value)
    return int(number) if number is not None and number.is_integer() else None


def _safe_slot_int(value):
    n = _safe_int(value)
    if n is None and isinstance(value, str):
        n = extract_slots(value).slot
    return n if n and 1 <= n <= 96 else None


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
    *, coverage: bool = False,
) -> tuple[dict[str, Any], _HistoryMetricSpec]:
    """Build parameterized multi-day same-slot SQL on `dws_panel` for ANY supported metric."""
    spec = _HISTORY_METRICS[metric]
    anchor_date = str(window["date"])[:10]
    anchor_slot = window.get("slot")
    start_date = (date.fromisoformat(anchor_date) - timedelta(days=days)).isoformat()

    params = {"start_date": start_date, "end_date": anchor_date}
    filters = ["p.`date` BETWEEN :start_date AND :end_date"]
    if anchor_slot is not None:
        filters.append("p.slot = :slot")
        params["slot"] = int(anchor_slot)
    if coverage:
        filters.append(spec.valid_expr)
    for key in ("district", "street", "grid_id"):
        if scope.get(key):
            filters.append(f"g.{key} = :{key}")
            params[key] = scope[key]

    source = "FROM dws_panel AS p JOIN dim_grid AS g ON p.grid_id = g.grid_id WHERE " + " AND ".join(filters)
    if coverage:
        sql = f"SELECT COUNT(DISTINCT p.grid_id) AS union_count, COUNT(*) AS observed_total {source} LIMIT 1"
    elif details and anchor_slot is not None:
        sql = f"SELECT p.`date`, p.slot, {spec.detail_select} {source} ORDER BY p.`date`, p.grid_id LIMIT 500"
    else:
        grain = "p.`date`" + (", p.slot" if anchor_slot is not None else ", p.grid_id" if details else "")
        columns = f"{spec.summary_expr}, SUM(CASE WHEN {spec.valid_expr} THEN 1 ELSE 0 END) AS observed_count"
        if not details:
            columns += ", COUNT(DISTINCT p.grid_id) AS grid_count, COUNT(*) AS record_count"
        order = "p.`date`, p.grid_id" if details else "p.`date`"
        sql = f"SELECT {grain}, {columns} {source} GROUP BY {grain} ORDER BY {order} LIMIT 500"
    return {"sql": sql, "params": params, "limit": 500, "method": "template"}, spec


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
    allowed = ("district", "street", "grid_id", "data_date", "slot", "top_n", "direction", "group_by",
               "metric", "threshold", "op", "count_of", "threshold_scope", "compare_districts", "date_range", "slot_window")
    return {k: v for k, v in slots_dict.items() if k in allowed and v is not None and v != []}


def _measure(metric):
    return dict(key=metric.key, label=metric.label, formula=metric.formula, unit=metric.unit)


def _parity_query(goal: str, scope: dict[str, Any], extra: dict[str, Any]):
    """Controlled offline aggregate used to prove realtime/forecast parity against Hive."""
    scope = {k: v for k, v in scope.items() if k in ("district", "street", "grid_id") and v}
    day = str(extra.get("date") or "")[:10]
    if len(day) != 10:
        raise ValueError("跨通道对账缺少目标日期。")
    params: dict[str, Any] = {"date": day}
    join = ""
    where = ["p.`date` = :date"]
    if scope.get("district") or scope.get("street"):
        join = " JOIN dim_grid AS g ON p.grid_id = g.grid_id"
        if scope.get("district"):
            where.append("g.district = :scope_district")
            params["scope_district"] = scope["district"]
        if scope.get("street"):
            where.append("g.street = :scope_street")
            params["scope_street"] = scope["street"]
    elif scope.get("grid_id"):
        where.append("p.grid_id = :scope_grid_id")
        params["scope_grid_id"] = scope["grid_id"]
    tables = ["dws_panel"] + (["dim_grid"] if join else [])
    if goal == "realtime_parity":
        slot = _safe_slot_int(extra.get("slot"))
        if slot is None:
            raise ValueError("实时窗口对账缺少时段。")
        params["slot"] = slot
        where.append("p.slot = :slot")
        sql = (
            "SELECT p.`date` AS `date`, p.slot AS slot, "
            "SUM(CASE WHEN p.missing_power = 0 THEN p.charge_load_kw END) AS charge_load_kw, "
            "SUM(CASE WHEN p.missing_power = 0 AND p.charge_load_kw IS NOT NULL THEN 1 ELSE 0 END) AS observed_count, "
            "SUM(CASE WHEN p.missing_vehicle = 0 THEN p.veh_count END) AS veh_count, "
            "SUM(CASE WHEN p.missing_vehicle = 0 THEN p.charging_veh_count END) AS charging_veh_count, "
            "COUNT(CASE WHEN p.missing_vehicle = 0 THEN p.veh_count END) AS observed_vehicle_count, "
            "COUNT(CASE WHEN p.missing_vehicle = 0 THEN p.charging_veh_count END) AS observed_charging_count, "
            "SUM(p.missing_power) AS missing_power_count, SUM(p.missing_vehicle) AS missing_vehicle_count, "
            "COUNT(*) AS grid_count "
            f"FROM dws_panel AS p{join} WHERE {' AND '.join(where)} GROUP BY p.`date`, p.slot LIMIT 500"
        )
        return sql, params, tables, {"date": day, "slot": slot}, "charge_load_kw", "kW"
    if goal == "forecast_actual_parity":
        window = extra.get("slot_window")
        if isinstance(window, (list, tuple)) and len(window) == 2:
            start, end = _safe_slot_int(window[0]), _safe_slot_int(window[1])
            if start is None or end is None or not 1 <= start <= end <= 96:
                raise ValueError("预测实际基准对账缺少有效目标时段。")
        else:
            start = _safe_slot_int(extra.get("from_slot") or extra.get("slot"))
            horizon = _safe_int(extra.get("horizon")) or 1
            if start is None or not 1 <= horizon <= 96 or start + horizon - 1 > 96:
                raise ValueError("预测实际基准对账缺少有效目标时段。")
            end = start + horizon - 1
        params.update(start_slot=start, end_slot=end)
        where.append("p.slot BETWEEN :start_slot AND :end_slot")
        sql = (
            "SELECT p.`date` AS `date`, p.slot AS slot, "
            "SUM(CASE WHEN p.missing_power = 0 THEN p.charge_load_kw END) AS actual_kw "
            f"FROM dws_panel AS p{join} WHERE {' AND '.join(where)} "
            "GROUP BY p.`date`, p.slot ORDER BY p.slot LIMIT 500"
        )
        return sql, params, tables, {"date": day, "from_slot": start, "slot_window": [start, end],
                                     "target_slots": list(range(start, end + 1))}, "actual_kw", "kW"
    raise ValueError("未知的跨通道对账类型。")


async def select_strategy_node(state: QueryState, config: dict[str, Any]) -> dict[str, Any]:
    """Compile a logical request, then authorize one physical read."""
    cfg = (config or {}).get("configurable") or {}
    plan = prepare_read(state, cfg)
    bind_route(plan, state["task"], cfg)
    return plan


def _notify_trace(configurable: dict[str, Any], **payload: Any) -> None:
    emit = configurable.get("on_progress") or getattr(configurable.get("budget"), "progress_hook", None)
    if not callable(emit):
        return
    try:
        emit(**payload)
    except Exception:
        pass


def bind_route(plan: dict, task: dict, cfg: dict) -> None:
    if not plan.get("error"):
        try:
            route(plan, task, cfg, _resolve_tools(cfg))
        except (ValueError, LookupError) as exc:
            plan.update(error=str(exc), error_code="UNAVAILABLE" if isinstance(exc, LookupError) else "INVALID_TASK",
                        actual_source="未执行", certified=False,
                        params={}, sql=None, display_sql=None)
    decision = plan.get("route_decision")
    if isinstance(decision, dict) and decision.get("chosen") and not decision.get("cached"):
        chosen = str(decision.get("chosen"))
        label = {"mysql": "MySQL", "hive": "Hive", "hbase": "HBase"}.get(chosen, chosen)
        _notify_trace(
            cfg, kind="route", actor="data", status="ok",
            title=f"选源评分 → {label}",
            detail=decision.get("reason") or describe_route(decision),
            routes=[compact_route(decision)],
            meta={"chosen": chosen, "mode": decision.get("mode"), "cached": False},
        )


def prepare_read(state: QueryState, configurable: dict[str, Any]) -> dict[str, Any]:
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
        extra = reconcile(task, raw_slots, _normalize_metric_key, configurable.get("sections"))
    except (TypeError, ValueError, OverflowError) as exc:
        condition_error = exc
        extra = {}
    source_hint = extra.get("source") or (source_hint if condition_error else "auto")
    task["source_hint"] = source_hint
    state["task"] = task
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
    if (structured and (extra.get("group_by") == ["date"] or extra.get("partition_by") == ["date"])
            and not (slots.data_date or slots.date_range)):
        slots.date_range = (VALID_DATE_MIN, VALID_DATE_MAX)
        extra["date_range"] = list(slots.date_range)
    slots_dict = {k: list(v) if isinstance(v, tuple) else v for k, v in asdict(slots).items()}
    slots_dict.update({k: extra[k] for k in ("threshold_scope", "direction") if extra.get(k)})
    scope = {k: slots_dict[k] for k in ("district", "street", "grid_id") if slots_dict[k]}

    metric = _normalize_metric_key(slots.metric) or _normalize_metric_key(extra.get("metric")) or ""
    unit = _UNIT_BY_METRIC.get(metric, "")

    def _finish_error(err, *, code="INVALID_TASK", expected_source="mysql", tool_name=SQL_TOOL_NAME,
                      window=None, goal=None):
        return dict(strategy="fallback", tool_name=tool_name, params={}, sql=None, display_sql=None,
                    rows=[], repair_attempts=0, error=err, error_code=code, out_of_range=code == "OUT_OF_RANGE",
                    goal=goal or explicit_goal, slots=slots_dict, scope=scope, window=window or {},
                    metric=metric, unit=unit, expected_source=expected_source, actual_source="未执行",
                    certified=False, semantic_summary={})

    def plan(goal, window, params, semantic, *, key, unit, tool=SQL_TOOL_NAME, strategy="tool_lookup", display=None):
        """All routes expose the same evidence metadata. Engine selection happens in bind_route."""
        sql = params.get("sql")
        if sql and display is None:
            display = _inline_sql_params(sql, params["params"])
        return dict(strategy=strategy, tool_name=tool, params=params, sql=sql, display_sql=display,
                    repair_attempts=0, error="", error_code="", out_of_range=False, goal=goal,
                    slots=slots_dict, scope=scope, window=window, metric=key, unit=unit,
                    expected_source=source_hint if tool == SQL_TOOL_NAME else ENGINES[tool],
                    certified=semantic["certified"], semantic_summary=semantic)

    # 1. Upfront safety, scope & date-range guards
    if not question and not explicit_goal and not task.get("query_spec"):
        return _finish_error("查询子任务缺少问题描述。")

    if _FORBIDDEN_OBJECT_RE.search(question) or _FORBIDDEN_OBJECT_RE.search(original):
        return _finish_error(
            "安全边界限制：仅允许对 18 张授权数据表进行只读分析查询，已拒绝访问系统表或危险操作。",
            code="FORBIDDEN_QUERY",
        )

    if condition_error is not None:
        outside = isinstance(condition_error, OutsideCoverage)
        reason = str(condition_error) if isinstance(condition_error, ValueError) else "查询条件格式不正确。"
        return _finish_error(reason, code="OUT_OF_RANGE" if outside else "INVALID_TASK",
                             expected_source=source_hint)
    if explicit_goal == "curve" and (slots.date_range or slots.slot_window) and source_hint in ("auto", "mysql", "hive"):
        explicit_goal = "time"

    if (source_hint in ("hbase", "forecast", "realtime") or explicit_goal in ("latest", "curve", "forecast", "grid_latest", "street_daily")) and (
        extra.get("date_range") or extra.get("compare_districts") or extra.get("street_keys")
        or extra.get("threshold") is not None or extra.get("top_n")
    ):
        return _finish_error("指定来源不支持这些筛选、区间或排名条件。", expected_source=source_hint)

    # Cross-channel parity aggregates: deterministic offline counterparts for
    # realtime completed windows and forecast actual baselines. Only SQL
    # engines are eligible; both sides execute this exact same query.
    if explicit_goal in ("realtime_parity", "forecast_actual_parity"):
        if source_hint not in ("auto", "mysql", "hive"):
            return _finish_error("跨通道对账仅支持 MySQL 或 Hive 离线聚合。", expected_source=source_hint)
        try:
            sql, bind, tables, parity_window, metric_key, unit_key = _parity_query(explicit_goal, scope, extra)
        except ValueError as exc:
            return _finish_error(str(exc), expected_source=source_hint, window={}, goal=explicit_goal)
        semantic = dict(
            metrics=[dict(key=metric_key, label=metric_key, formula="offline parity aggregate", unit=unit_key)],
            filters={**scope, "date": parity_window["date"]}, grain="slot", tables=tables, certified=True,
        )
        params = dict(sql=sql, params=bind, limit=500, method="semantic")
        return plan(explicit_goal, parity_window, params, semantic, key=metric_key, unit=unit_key,
                    strategy="semantic")

    # Certified diagnostic templates, invoked by business tools only.
    if explicit_goal in FAULT_GOALS or explicit_goal in ("gap_top", "gap_idle", "gap_energy"):
        if source_hint not in ("auto", "hive", "mysql") or (
            scope and explicit_goal not in FAULT_GOALS and "grid_id" in scope
        ) or slots.slot or slots.date_range:
            return _finish_error("该诊断模板不支持指定来源、日期区间或单时段范围，未扩大范围查询。")
        window, params, semantic = _build_diagnostic_query(explicit_goal, scope, extra, slots)
        measure = semantic["metrics"][0]
        return plan(explicit_goal, window, params, semantic, key=measure["key"], unit=measure["unit"])

    # 2. Controlled Multi-day Same-Slot Historical Summary / Grid Details
    is_history_details = bool(extra.get("details_only") or explicit_goal == "details")
    period = extra.get("days") is not None and (window_ref or source_hint == "hive" or slots.slot is not None)
    if explicit_goal in ("history", "coverage") or is_history_details or period:
        if source_hint not in ("auto", "hive", "mysql") or slots.date_range or slots.compare_districts:
            return _finish_error("指定来源或范围不支持历史同期查询。")
        if metric and metric not in _HISTORY_METRICS:
            return _finish_error("指定指标不支持历史同期查询。")
        days = extra.get("days", 5)
        anchor_date = str(window_ref.get("date") or slots.data_date or VALID_DATE_MAX)[:10]
        anchor_slot = _safe_slot_int(window_ref["slot"]) if window_ref.get("slot") is not None else slots.slot
        win = dict(window_ref, date=anchor_date)
        if anchor_slot is not None:
            win["slot"] = anchor_slot
        goal = "coverage" if explicit_goal == "coverage" else ("details" if is_history_details else "history")
        if goal == "coverage" and anchor_slot is None:
            return _finish_error("同期网格覆盖核验必须指定时段。", code="MISSING_SCOPE")
        sql_params, mspec = build_multi_day_history_sql(
            scope, win, days, is_history_details, metric or "charge_load_kw", coverage=goal == "coverage",
        )
        start_date = sql_params["params"]["start_date"]
        if start_date < VALID_DATE_MIN or anchor_date > VALID_DATE_MAX:
            return _finish_error(
                f"历史同期需要 {start_date} 起的数据，超出系统历史覆盖范围（{VALID_DATE_MIN} 至 {VALID_DATE_MAX}）。",
                code="OUT_OF_RANGE", expected_source=source_hint, window=win, goal=goal)
        filters = {**scope, "date_range": [start_date, anchor_date]}
        if anchor_slot is not None:
            filters["slot"] = anchor_slot
        semantic = dict(metrics=[_measure(mspec)],
                        filters=filters, grain="grid_slot" if is_history_details else "date_slot",
                        tables=["dws_panel", "dim_grid"], certified=True)
        return plan(goal, win, sql_params, semantic, key=mspec.key, unit=mspec.unit)

    # 3. Controlled Forecast Lookup (`published` / `alerts` / `series` / `overview` / `rules` / `grid`)
    if source_hint == "forecast" or explicit_goal == "forecast":
        if source_hint not in ("auto", "forecast"):
            return _finish_error("指定来源不支持预测。")
        fc_query = str(extra.get("query") or "published").strip().lower()
        horizon = extra.get("horizon", 1)
        experiment = str(extra.get("experiment") or "rolling").lower()
        if experiment not in ("rolling", "blind"):
            return _finish_error("未知预测模式。", expected_source="forecast")
        day = str(extra.get("date") or slots.data_date or VALID_DATE_MAX)[:10]
        fc_params = {"query": fc_query, **scope}
        if fc_query != "rules":
            fc_params["experiment"] = experiment
        if fc_query == "published":
            goal = "forecast"
            origin_slot = _safe_slot_int(window_ref.get("slot"))
            fc_window = {}
            if window_ref.get("date") and origin_slot is not None:
                origin_date = str(window_ref["date"])[:10]
                valid, outside = compute_next_windows(origin_date, origin_slot, horizon)
                day, first_slot = (valid or outside)[0]
                fc_window.update(origin_date=origin_date, origin_slot=origin_slot)
                issued = window_ref.get("window_end")
            else:
                first_slot = extra.get("from_slot") or slots.slot
                if not first_slot:
                    return _finish_error("预测缺少起算窗口或目标时段，未采用默认时段。",
                                         tool_name="forecast_lookup", expected_source="forecast")
                valid, outside = compute_next_windows(day, first_slot - 1, horizon) if first_slot > 1 else (
                    [(day, s) for s in range(1, min(97, 1 + horizon))], []
                )
                issued = extra.get("issued_before")
            dates = valid + outside
            fc_params.update(date=day, from_slot=first_slot, horizon=horizon)
            fc_window.update(date=day, slot=first_slot, target_date=day,
                             target_slots=[s for _, s in dates], horizon=horizon)
            if issued:
                fc_window["issued_before"] = fc_params["issued_before"] = issued
            if day != VALID_DATE_MAX or outside or len({d for d, _ in valid}) > 1:
                bad_d, bad_s = (outside or dates)[0]
                return _finish_error(
                    f"目标时段 {bad_d} 第 {bad_s} 段超出本批次预测覆盖范围（仅支持 {VALID_DATE_MAX} 第 1 至 96 段）。",
                    code="OUT_OF_RANGE", expected_source="forecast", tool_name="forecast_lookup",
                    window=fc_window, goal=goal)
            if ((extra.get("date") and extra["date"] != day)
                    or any(extra[key] != first_slot for key in ("slot", "from_slot") if key in extra)
                    or (extra.get("issued_before") and extra["issued_before"] != fc_window.get("issued_before"))):
                return _finish_error("指定的预测日期、目标时段或发布时间与起算窗口不一致。",
                                     expected_source="forecast", tool_name="forecast_lookup")
            fc_window["experiment"] = experiment
        else:
            goal = f"forecast_{fc_query}"
            fc_params["date"] = day
            if fc_query == "alerts":
                fc_params.update(from_slot=extra.get("from_slot") or slots.slot or 73, horizon=horizon)
            elif fc_query in ("grid", "series") and slots.slot is not None:
                fc_params["slot"] = slots.slot
            requested = fc_params.get("slot") or fc_params.get("from_slot")
            first = requested or 1
            last = first + fc_params.get("horizon", 1) - 1
            targets = list(range(first, last + 1)) if fc_query in ("alerts", "grid") else []
            fc_window = dict(date=day, slot=requested, target_date=day, target_slots=targets)
            if fc_query != "rules":
                fc_window["experiment"] = experiment
                if day != VALID_DATE_MAX or not 1 <= first <= last <= 96:
                    return _finish_error(
                        f"预测发布范围为 {VALID_DATE_MAX} 第 1 至 96 段，请选择范围内的时段。",
                        code="OUT_OF_RANGE", expected_source="forecast", tool_name="forecast_lookup",
                        window=fc_window, goal=goal)

        eff_metric = "predicted_kw" if goal == "forecast_series" else (metric or "charge_load_kw")
        semantic = dict(
            metrics=[
                dict(key="predicted_charge_load_kw", label="预测充电负荷", formula="published forecast", unit="kW"),
                dict(key="predicted_charging_veh_count", label="预测充电车数", formula="published forecast", unit="辆"),
            ],
            filters={**scope, "date": day}, tables=["ads_forecast"], certified=True,
            grain="grid_slot" if fc_query in ("published", "alerts", "grid") else "slot",
        )
        return plan(goal, fc_window, fc_params, semantic, key=eff_metric,
                    unit=_UNIT_BY_METRIC.get(eff_metric, "kW"), tool="forecast_lookup")

    # 4. Controlled Realtime Stats (`completed` / `overview` / `alerts` / `rules` / `timeseries`)
    if source_hint == "realtime" or explicit_goal == "latest":
        if source_hint not in ("auto", "realtime"):
            return _finish_error("指定来源不支持实时查询。")
        rt_query = str(extra.get("query") or "completed").strip().lower()
        rt_params: dict[str, Any] = {"query": rt_query, **scope}
        if rt_query == "completed" and metric and metric not in ("charge_load_kw", "energy_kwh", "veh_count", "charging_veh_count"):
            return _finish_error("实时已完成窗口不能直接提供该指标，需补齐对应测量值或容量。",
                                 tool_name="realtime_stats", expected_source="realtime")
        requested = {}
        req_date = extra.get("date") or slots.data_date
        if req_date and not isinstance(req_date, (dict, list, bool)):
            requested["date"] = str(req_date)[:10]
        if slots.slot is not None:
            requested["slot"] = slots.slot
        if rt_query != "rules":
            rt_params.update(requested)
            if rt_query != "completed":
                rt_params.setdefault("date", VALID_DATE_MAX)

        goal = "latest" if rt_query == "completed" else f"realtime_{rt_query}"
        eff_metric = metric or "charge_load_kw"
        eff_unit = _UNIT_BY_METRIC.get(eff_metric, "kW")
        definition = get_metric(eff_metric)
        table = {"alerts": "rt_alert", "rules": "rt_rule_config"}.get(rt_query, "rt_grid_15min")
        filters = {**scope, "date": rt_params["date"]} if "date" in rt_params else scope.copy()
        semantic = dict(metrics=[dict(key=eff_metric, label=definition.label if definition else eff_metric, unit=eff_unit)],
                        filters=filters, grain="window", tables=[table], certified=True)
        return plan(goal, {f"requested_{k}": v for k, v in requested.items()}, rt_params, semantic,
                    key=eff_metric, unit=eff_unit, tool="realtime_stats")

    # A point request describes a grain. Build the same validated specification
    # before choosing a key lookup or an equivalent SQL read.
    lookup = {
        "grid_latest": "grid_latest", "street_daily": "street_daily", "grid_15min": "grid_15min",
        "grid_curve": "grid_15min", "curve": "street_15min",
    }.get(explicit_goal)
    if not lookup and source_hint == "hbase" and not structured:
        if scope.get("grid_id"):
            lookup = "grid_15min" if slots.slot or extra.get("group_by") == ["slot"] else "grid_latest"
        elif scope.get("street"):
            lookup = "street_daily" if metric == "energy_kwh" else "street_15min"
    if lookup:
        if lookup == "grid_latest" and slots.data_date not in (None, VALID_DATE_MAX):
            return _finish_error("最新网格快照无法代替历史日数据。", code="OUT_OF_RANGE")
        if lookup == "grid_15min" and not slots.data_date:
            return _finish_error("网格分时点查必须指定日期。", code="MISSING_SCOPE")
        metric = metric or {"grid_latest": "avg_charge_load_kw", "street_daily": "energy_kwh"}.get(
            lookup, "charge_load_kw")
        slots_dict["metric"] = extra["metric"] = metric
        if lookup in ("street_15min", "grid_15min") and not slots.slot:
            extra.setdefault("group_by", ["slot"])
            extra.setdefault("intent", "time")
        if source_hint == "hbase":
            try:
                matched = resolve_access_path(extra)
            except ValueError:
                matched = None
            if matched is None or matched.lookup_type != lookup:
                return _finish_error("该点查不支持指定的范围、指标或时间粒度。")
        structured = True

    default_date = slots.data_date or VALID_DATE_MAX
    wants_open_sql = task.get("action") == "submit_read_query"
    locked_keys = extra.get("street_keys")
    if not wants_open_sql:
        if locked_keys:
            if (not metric or slots.threshold is not None or slots.date_range or slots.slot_window or slots.compare_districts
                    or scope.get("grid_id") or scope.get("street")
                    or (scope.get("district") and any(k[0] != scope["district"] for k in locked_keys))):
                return _finish_error("锁定街镇名单与查询范围或指标冲突。")
            rule_spec = QuerySpec(
                intent="aggregate", metrics=[metric], group_by=["district", "street"],
                street_keys=locked_keys, date=default_date, slot=slots.slot, limit=len(locked_keys),
            )
            confidence = 1.0
        else:
            rule_spec, confidence = (None, 1.0) if structured else parse_rule_based(
                question or "查询", slots, default_date=default_date)
            if rule_spec:
                try:
                    rule_spec = apply_conditions(rule_spec, extra, slots, original, question)
                except ValueError as exc:
                    return _finish_error(str(exc))
            elif structured or (extra.get("intent") == "time" and extra.get("metric")
                                and "top_n" not in extra and "direction" not in extra):
                try:
                    rule_spec, confidence = standard_spec(extra, default_date), 1.0
                except (KeyError, ValueError):
                    if structured:
                        return _finish_error("标准口径无法完整表达这些条件，请核对指标、分组和筛选范围。")
        if rule_spec:
            try:
                compiled = compile_queryspec(
                    rule_spec, default_date=default_date,
                    window_summary=(configurable.get("window_summary", False)
                                    and source_hint in ("mysql", "auto") and task.get("preferred_source") != "hive"
                                    and "mysql" not in (task.get("exclude_sources") or [])),
                )
            except (KeyError, ValueError):
                compiled = None
            if compiled:
                lead_metric = rule_spec.metrics[0] if rule_spec.metrics else (metric or "")
                sem_window = {k: v for k, v in (("date", rule_spec.date), ("slot", rule_spec.slot)) if v is not None}
                certified = confidence >= 0.7 or bool(task.get("query_spec"))
                semantic = dict(
                    metrics=[_measure(m) for m in map(get_metric, rule_spec.metrics) if m],
                    filters={**{f.field: f.value for f in rule_spec.filters}, **sem_window},
                    grain=compiled.grain, tables=list(compiled.tables), certified=certified,
                )
                sem_window.update({k: slots_dict[k] for k in ("date_range", "slot_window") if slots_dict.get(k)})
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
                    if rule_spec.partition_by:
                        confirmed["partition_by"] = list(rule_spec.partition_by)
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

                params = dict(sql=compiled.sql, params=compiled.params, limit=500, method="semantic")
                return plan("locked_streets" if locked_keys else rule_spec.intent, sem_window, params, semantic,
                            key=lead_metric, unit=compiled.unit or _UNIT_BY_METRIC.get(lead_metric, ""),
                            strategy="semantic" if certified else "fallback", display=compiled.display_sql)

        return _finish_error("当前标准口径无法保留全部条件，未执行查询。")
    if any(t in question + original for t in ("总额定功率", "额定总功率")):
        if metric and metric != "capacity_kw":
            return _finish_error("metric 与用户要求的总额定功率不一致。")
        metric = slots_dict["metric"] = "capacity_kw"
        unit = "kW"
    if extra.get("group_by"):
        slots_dict["group_by"] = extra["group_by"]
    if locked_keys:
        return _finish_error("当前标准口径无法保留全部条件，未执行查询。")
    # SQL generation is an explicit agent action, never an implicit compiler fallback.
    allowed_tables = configurable.get("allowed_tables", TABLE_CATALOG)
    candidates = configurable.get("candidate_tables")
    if candidates is None:
        candidates = [m.name for m in retrieve_relevant_tables(question, top_k=6)]
    candidate_tables = [name for name in candidates if name in allowed_tables and name in TABLE_CATALOG]
    if not candidate_tables:
        return _finish_error("本次任务没有可访问的相关数据表。", code="FORBIDDEN_QUERY")
    if not callable(configurable.get("decide")):
        return _finish_error("当前无法生成受控 SQL，请使用标准指标或稍后重试。", code="LLM_UNAVAILABLE",
                             expected_source=source_hint)
    window = {k: extra[k] for k in ("date", "date_range", "slot", "slot_window") if k in extra}
    definition = get_metric(metric) if metric else None
    semantic = dict(metrics=[dict(key=metric, label=definition.label, unit=unit)] if definition else [],
                    filters={**scope, **window}, grain="custom", tables=candidate_tables, certified=False)
    params = {"limit": min(500, max(1, int(settings.nl2sql_max_rows)))}
    return dict(plan(explicit_goal or "custom", window, params, semantic, key=metric, unit=unit, strategy="model_sql"),
                candidate_tables=candidate_tables)


async def _execute_tool_with_budget(
    tool_name: str, params: dict[str, Any], configurable: dict[str, Any], summary: str,
    *, workload: str | None = None,
) -> dict[str, Any]:
    settings = _resolve_settings(configurable)
    eff_params = dict(params)
    engine = str(eff_params.get("engine") or ENGINES.get(tool_name, "mysql")).lower()
    is_sql = tool_name == SQL_TOOL_NAME
    budget_cap = sql_timeout(engine, settings, eff_params.get("timeout_s")) if is_sql else 10.0
    remaining = _remaining_seconds(configurable, default_budget=budget_cap)
    if remaining <= 0:
        return {"rows": [], "status": "timeout", "engine": engine, "error": f"{summary}超时。", "elapsed_ms": 0.0}

    budget = min(budget_cap, remaining)
    if is_sql:
        eff_params["timeout_s"] = budget
    tool = _resolve_tools(configurable).get(tool_name)
    if tool is None:
        return {"rows": [], "status": "unavailable", "engine": engine,
                "error": f"未注册查询工具：{tool_name}", "elapsed_ms": 0.0}

    started = time.perf_counter()
    begin_inflight(engine)
    try:
        try:
            async with asyncio.timeout(budget):
                result = await tool.aexecute(eff_params)
        except TimeoutError:
            result = {"rows": [], "status": "timeout", "engine": engine, "error": f"{summary}超时。"}
        except (ValueError, OSError, RuntimeError):
            result = {"rows": [], "status": "unavailable", "engine": engine, "error": "数据源当前不可用，请稍后重试。"}
    finally:
        end_inflight(engine)

    if result.get("error"):
        code = {"query_error": "SQL_EXECUTION_ERROR", "timeout": "TIMEOUT"}.get(result.get("status"), "")
        result["error"] = display_error(result["error"], code)

    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
    result.setdefault("elapsed_ms", elapsed_ms)

    ports = configurable.get("ports")
    if getattr(ports, "mode", "") == "mock" or engine in getattr(ports, "sources", ()):
        result["mode"] = "mock"
        if result.get("status") not in ("ok", "empty") and result.get("error_kind") != "source_mismatch":
            result["source"] = "mock." + (eff_params.get("engine") or engine)
    measured = float(result.get("elapsed_ms") or elapsed_ms)
    threshold = 5.0 if is_sql else 0.5
    real_ok = (result.get("mode") == "real" and result.get("status") in ("ok", "empty"))
    if engine == "hbase":
        warm_sample = result.get("read_ms")
        warm_ms = float(warm_sample) if warm_sample not in (None, 0, 0.0) else measured
        if real_ok and warm_ms >= threshold:
            record_latency(engine, warm_ms, workload or "hbase")
        connect_ms = float(result.get("connect_ms") or 0.0)
        if real_ok and connect_ms >= 5.0:
            record_latency("hbase", connect_ms, "hbase:connect")
    elif engine in ("mysql", "hive") and real_ok and measured >= threshold:
        record_latency(engine, measured, workload or "sql")
    return result


def _rejected_sql(code, reason, **fields):
    return dict(error=reason, error_code=code, rows=[],
                tool_result=dict(rows=[], status="rejected", error=reason), **fields)


def _query_trace(state, tool, res, params, rows, engine, source, sql, summary):
    task = state.get("task") or {}
    route = state.get("strategy") or "fallback"
    kind = {"model_sql": "llm", "fallback": "fallback"}.get(route, "template" if tool == SQL_TOOL_NAME else "lookup")
    trace = dict(
        step=int(task.get("step") or 1), task_id=str(task.get("task_id") or "query"), role="query",
        attempt=int(task.get("attempt") or 1), tool=tool, engine=engine, strategy=kind,
        elapsed_ms=float(res.get("elapsed_ms") or 0.0), row_count=len(rows), source=source,
        summary=summary, sql=sql, params=params.get("params", params),
    )
    for key in ("read_ms", "connect_ms"):
        if res.get(key) is not None:
            trace[key] = float(res[key])
    if isinstance(state.get("route_decision"), dict):
        trace["route"] = compact_route(state["route_decision"])
    return trace


async def _execute_read(state, configurable, tool, params, display_sql, *, summary, is_repair=False):
    """Record the same source, execution outcome and audit trail for every read."""
    decision = state.get("route_decision") or {}
    planned_engine = str(params.get("engine") or ENGINES.get(tool, "mysql")).lower()
    workload_key = None
    if decision.get("chosen") == planned_engine:
        candidate = next((item for item in decision.get("candidates") or []
                          if item.get("engine") == planned_engine), {})
        workload_key = candidate.get("telemetry_key")
    res = await _execute_tool_with_budget(tool, params, configurable, summary, workload=workload_key)
    status = str(res.get("status") or "unavailable")
    rows = list(res.get("rows") or [])
    generated = state.get("strategy") == "model_sql"
    engine = params.get("engine") or ENGINES.get(tool, "mysql")
    if not generated:
        engine = str(res.get("engine") or engine).lower()
    source = str(res.get("source") or ("cpw_app" if generated else tool))
    outcome = status if status in ("ok", "empty") else "failed"
    action = "返回" if generated else "取得"
    trace = _query_trace(state, tool, res, params, rows, engine, source, display_sql,
                         res.get("error") or f"{summary}，{action} {len(rows)} 行")
    trace.update(read_id=res.get("read_id"), status=outcome)
    if generated:
        trace["attempt"] = 2 if is_repair else 1
    code = ""
    if status == "query_error":
        code = "SQL_EXECUTION_ERROR"
    elif outcome == "failed":
        code = ({"timeout": "TIMEOUT", "rejected": "AST_REJECTED"}.get(status, "DATA_SOURCE_UNAVAILABLE")
                if generated else status.upper())
    result = dict(display_sql=display_sql, rows=rows, tool_result=res, actual_source=source,
                  error=str(res.get("error") or ""), error_code=code, trace=[*(state.get("trace") or []), trace])
    if not generated:
        result.update(error_kind=str(res.get("error_kind") or ""), expected_source=str(state.get("expected_source") or engine))
    return result


async def generate_model_sql(
    state: QueryState,
    configurable: dict[str, Any],
    *,
    is_repair: bool = False,
) -> dict[str, Any]:
    """Generate, guard and bind one canonical MySQL model SQL without executing it.

    Returns either an error receipt (``error`` present) or a prepared plan dict
    containing ``sql`` (canonical MySQL with named placeholders), ``bindings``,
    ``display_sql``, ``tables``, ``verified`` and ``repair_attempts``.
    """
    settings = _resolve_settings(configurable)
    task = state.get("task") or {}
    question = str(task.get("question") or "").strip()
    clean_slots = _clean_slots_for_sql_bind(dict(state.get("slots") or {}))
    attempts = 1 if is_repair else int(state.get("repair_attempts") or 0)
    table_metas = [TABLE_CATALOG[name] for name in state["candidate_tables"]]
    system_prompt = _build_model_sql_system_prompt(table_metas)
    max_rows = min(500, max(1, int((state.get("params") or {}).get("limit") or settings.nl2sql_max_rows)))
    engine = str((state.get("params") or {}).get("engine") or "mysql")
    pair = bool(configurable.get("reconcile_sources"))

    payload = {
        "question": question, "requirements": task.get("requirements") or [],
        "slots": clean_slots, "engine": "mysql" if pair else engine, "max_rows": max_rows,
        "candidate_tables": [m.name for m in table_metas],
        "checks": task.get("checks", []),
    }
    if pair:
        payload["engines"] = ["mysql", "hive"]
    system_prompt += (
        "\nUse candidate schema field names verbatim for grouping and return each grouping field. "
        "Use the confirmed metric key as the aggregate alias. For a requested highest/lowest single group, "
        "ORDER BY that aggregate alias alone and LIMIT 1. Do not substitute a date for an entity attribute."
    )
    if pair:
        system_prompt += (
            "\n本次查询用于 MySQL 与 Hive 同口径对账：只写两库通用的标准 SQL，避免方言专属函数"
            "（如 DATE_FORMAT、IFNULL 可改用 COALESCE、GROUP_CONCAT 等）；系统会把同一份已绑定查询"
            "转换并在两库分别执行，转换失败会明确报告，不能靠模型分别生成两份 SQL。"
        )
    if is_repair:
        payload["previous_sql"] = state.get("raw_sql")
        payload["validation_error"] = state.get("error")
        system_prompt += "\n只修正已说明的语法、分组、排序错误，禁止变更目标、范围、口径和授权。"
    budget = configurable.setdefault("sql_budget", {"remaining": settings.chat_sql_budget})
    # The second slot belongs exclusively to a repair of this same invocation.
    if budget["remaining"] <= 0 or bool(budget.get("started")) != is_repair:
        if is_repair:
            return {"deferred": True}
        return {"error": "本轮无可用的模型 SQL 额度。", "error_code": "INVALID_TASK", "rows": []}
    budget["remaining"] -= 1
    budget["started"] = True
    llm_out = await configurable["decide"](system_prompt, payload, "sql_repair" if is_repair else "sql")
    if not isinstance(llm_out, dict) or not isinstance(llm_out.get("sql"), str) or not llm_out["sql"].strip():
        _notify_trace(configurable, kind="sql", status="failed",
                      title="模型 SQL 未返回有效语句", detail="模型输出为空或缺少 sql 字段，本次自定义 SQL 未执行。")
        if is_repair and state.get("error"):
            # Preserve the original BIND_REJECTED / SQL_EXECUTION_ERROR rather than masking it with EMPTY_SQL.
            return {"repair_attempts": 1}
        return _rejected_sql("EMPTY_SQL", "模型未返回有效 SQL", raw_sql=None, repair_attempts=attempts)

    sql_thought = clean_thought(llm_out.get("thought") or llm_out.get("explanation"), limit=800)
    if sql_thought:
        _notify_trace(configurable, kind="thought", actor="data",
                      title="AI 思考 · SQL 修复" if is_repair else "AI 思考 · SQL 生成思路",
                      thought=sql_thought, thought_source="model")

    raw_sql = llm_out["sql"].strip()
    guard = validate_sql_ast(raw_sql, max_limit=max_rows)
    if not guard.allowed or not guard.rewritten_sql:
        reason = guard.reason or "未通过 6 关 AST 只读安全护栏校验"
        _notify_trace(configurable, kind="sql", status="failed", title="SQL AST 安全护栏未通过",
                      detail=reason, meta={"sql": raw_sql, "is_repair": is_repair})
        return _rejected_sql("AST_REJECTED", reason,
                             raw_sql=raw_sql, sql=None, display_sql=None, repair_attempts=attempts)
    if not guard.tables <= set(state["candidate_tables"]):
        _notify_trace(configurable, kind="sql", status="failed", title="SQL 访问表超出授权候选范围",
                      detail=f"查询表 {sorted(guard.tables)} 不在本次授权候选表内。")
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
        _notify_trace(configurable, kind="sql", status="failed", title="SQL 口径与参数绑定未通过",
                      detail=str(exc), meta={"sql": raw_sql, "is_repair": is_repair})
        return _rejected_sql("BIND_REJECTED", str(exc), raw_sql=raw_sql, sql=None,
                             display_sql=None, repair_attempts=attempts)

    display_sql = _inline_sql_params(bound_sql, bindings) if verified.get("include_ties") else guard.rewritten_sql
    sql_for_engine = bound_sql
    if pair:
        # Generate once in MySQL dialect, then deterministically translate the
        # same bound AST for the other engine before either read executes.
        try:
            sql_for_engine = transpile_sql(bound_sql, "hive")
        except ValueError:
            sql_for_engine = bound_sql
    table_text = "、".join(sorted(guard.tables or []))
    _notify_trace(
        configurable, kind="sql", status="ok",
        title=("SQL 修复并通过护栏" if is_repair else "SQL 生成并通过安全护栏"),
        detail=f"只读 SELECT · 表 {table_text} · 绑定参数 {len(bindings)} 个 · LIMIT ≤ {max_rows}"
               + (" · 同一逻辑 SQL 转换双方言对账" if pair else ""),
        meta={"sql": display_sql, "tables": sorted(guard.tables or []),
              "bindings_count": len(bindings), "is_repair": is_repair},
    )
    return {
        "raw_sql": raw_sql, "sql": bound_sql, "bindings": bindings, "verified": verified,
        "display_sql": display_sql, "max_rows": max_rows, "tables": list(guard.tables or []),
        "repair_attempts": attempts, "hive_sql": sql_for_engine,
        "slots": clean_slots,
    }


async def execute_prepared_model_sql(
    state: QueryState,
    configurable: dict[str, Any],
    *,
    prepared: dict[str, Any],
    sql: str,
    engine: str,
    display_sql: str,
    is_repair: bool = False,
) -> dict[str, Any]:
    """Execute one engine's already generated and bound model SQL plan."""
    max_rows = int(prepared["max_rows"])
    bindings = prepared["bindings"]
    verified = prepared.get("verified") or {}
    params = dict(sql=sql, params=bindings, limit=max_rows, engine=engine, method="model_sql")
    result = await _execute_read(state, configurable, SQL_TOOL_NAME, params, display_sql,
                                 summary="按已校验的模型 SQL 查询", is_repair=is_repair)
    res = result["tool_result"]
    rows = result["rows"]
    clean_slots = prepared.get("slots") or _clean_slots_for_sql_bind(dict(state.get("slots") or {}))
    sem_summary = dict(state.get("semantic_summary") or {}, certified=False)
    if res.get("tables"):
        sem_summary["tables"] = list(res["tables"])
    for key in ("group_by", "aggregates", "include_ties"):
        if verified.get(key):
            sem_summary[key] = verified[key]
    # Only report a rank when the binder verified ordering and the read succeeded.
    if res.get("status") == "ok":
        if verified.get("group_by") and clean_slots.get("top_n"):
            sem_summary["requested_top_n"] = clean_slots["top_n"]
        ranking = verified.get("ranked_by")
        if ranking and rows and rows[0].get(ranking["field"]) is not None:
            sem_summary["ranked_by"] = ranking

    result.update(raw_sql=prepared["raw_sql"], sql=sql, sql_bindings=bindings, params=params,
                  repair_attempts=int(prepared.get("repair_attempts") or 0), semantic_summary=sem_summary)
    return result


async def _generate_and_execute_model_sql(
    state: QueryState,
    configurable: dict[str, Any],
    *,
    is_repair: bool,
) -> dict[str, Any]:
    """Generate (or repair) model SQL -> 6-gate AST -> bind_generated_sql -> execute sql_query."""

    prepared = await generate_model_sql(state, configurable, is_repair=is_repair)
    if prepared.get("deferred"):
        return {}
    if prepared.get("error"):
        return prepared
    engine = str((state.get("params") or {}).get("engine") or "mysql")
    sql = prepared["sql"]
    display_sql = prepared["display_sql"]
    if engine == "hive":
        try:
            sql = transpile_sql(prepared["sql"], "hive")
            display_sql = _inline_sql_params(sql, prepared["bindings"])
        except ValueError as exc:
            return _rejected_sql("BIND_REJECTED", str(exc), raw_sql=prepared["raw_sql"],
                                 sql=None, display_sql=None, repair_attempts=prepared["repair_attempts"])
    return await execute_prepared_model_sql(
        state, configurable, prepared=prepared, sql=sql, engine=engine,
        display_sql=display_sql, is_repair=is_repair,
    )


async def _retry_after_hbase_failure(
    state: QueryState,
    configurable: dict[str, Any],
    result: dict[str, Any],
    summary: str,
) -> dict[str, Any] | None:
    """Re-route an optional (cost-chosen) HBase miss to the next best engine.

    Explicitly requested HBase never falls back silently. The failed HBase read stays in
    the read log and trace; only a non-explicit automatic route is retried.
    """
    decision = state.get("route_decision") or {}
    snapshot = state.get("_sql_fallback")
    res = result.get("tool_result") or {}
    status = str(res.get("status") or "")
    error_kind = str(res.get("error_kind") or "")
    # Only genuine source-health failures may fall back. A source mismatch or a
    # malformed/invalid HBase response must surface instead of hiding behind MySQL.
    if (decision.get("mode") != "cost" or decision.get("chosen") != "hbase"
            or status not in ("unavailable", "timeout")
            or error_kind not in ("unreachable", "timeout", "disabled")
            or not isinstance(snapshot, dict) or not snapshot.get("sql")
            or not isinstance(snapshot.get("params"), dict)):
        return None
    task = dict(state.get("task") or {})
    task["exclude_sources"] = sorted(set(task.get("exclude_sources") or []) | {"hbase"})
    failed_trace = list(result.get("trace") or [])
    alt: dict[str, Any] = dict(state)
    alt.update({key: deepcopy(value) for key, value in snapshot.items()})
    alt.pop("_sql_fallback", None)
    alt["route_decision"] = None
    alt["trace"] = failed_trace
    for key in ("error", "error_code", "error_kind", "tool_result", "rows", "source_note"):
        alt.pop(key, None)
    bind_route(alt, task, configurable)
    new_decision = alt.get("route_decision") or {}
    chosen = str(new_decision.get("chosen") or "")
    if alt.get("error") or not chosen or chosen == "hbase" or alt.get("tool_name") != SQL_TOOL_NAME:
        return None
    new_params = dict(alt.get("params") or {})
    raw_sql = str(new_params.get("sql") or "")
    guard = validate_sql_ast(raw_sql, max_limit=int(new_params.get("limit") or 500))
    if (not guard.allowed or not guard.rewritten_sql
            or not guard.tables <= set(configurable.get("allowed_tables", TABLE_CATALOG))):
        return None
    new_params["sql"] = guard.rewritten_sql
    alt["params"] = new_params
    display_sql = _inline_sql_params(guard.rewritten_sql, new_params.get("params") or {})
    label = {"mysql": "MySQL", "hive": "Hive"}.get(chosen, chosen)
    failure = str(res.get("error") or result.get("error") or "HBase 读取失败").rstrip("。")
    alt["source_note"] = f"{failure}，已自动回退 {label}。"
    fallback_result = await _execute_read(
        alt, configurable, SQL_TOOL_NAME, new_params, display_sql, summary=summary,
    )
    state.clear()
    state.update(alt)
    return fallback_result


async def execute_or_generate_node(state: QueryState, config: dict[str, Any]) -> dict[str, Any]:
    """Node 2: Execute controlled tool/semantic query OR generate & run model_sql."""
    configurable = (config or {}).get("configurable") or {}
    if state.get("error") or state.get("out_of_range"):
        return {}

    strategy = str(state.get("strategy") or "fallback")
    if strategy == "model_sql":
        if state.get("sql_prepared"):
            params = dict(state.get("params") or {})
            raw_sql = str(params.get("sql") or "")
            guard = validate_sql_ast(raw_sql, max_limit=int(params.get("limit") or 500))
            allowed = set(configurable.get("allowed_tables", TABLE_CATALOG))
            if (not guard.allowed or not guard.rewritten_sql
                    or not set(guard.tables or []) <= allowed):
                return _rejected_sql("AST_REJECTED", guard.reason or "SQL 未通过 6 关 AST 安全护栏校验")
            params["sql"] = guard.rewritten_sql
            display_sql = state.get("display_sql") or _inline_sql_params(guard.rewritten_sql, params.get("params") or {})
            result = await _execute_read(state, configurable, SQL_TOOL_NAME, params, display_sql,
                                         summary="按已校验的模型 SQL 查询")
            sem_summary = dict(state.get("semantic_summary") or {}, certified=False)
            res = result.get("tool_result") or {}
            if res.get("tables"):
                sem_summary["tables"] = list(res["tables"])
            verified = (state.get("model_binding") or {})
            for key in ("group_by", "aggregates", "include_ties"):
                if verified.get(key):
                    sem_summary[key] = verified[key]
            result.update(raw_sql=state.get("raw_sql"), sql=params["sql"],
                          sql_bindings=params.get("params"), params=params,
                          repair_attempts=int(state.get("repair_attempts") or 0),
                          semantic_summary=sem_summary)
            return result
        return await _generate_and_execute_model_sql(state, configurable, is_repair=False)

    task = state.get("task") or {}
    tool_name = state.get("tool_name") or SQL_TOOL_NAME
    params = dict(state.get("params") or {})

    # Mandatory AST check before executing any SQL through sql_query
    if tool_name == SQL_TOOL_NAME:
        raw_sql = str(params.get("sql") or "")
        guard = validate_sql_ast(raw_sql, max_limit=int(params.get("limit") or 500))
        if (not guard.allowed or not guard.rewritten_sql
                or not guard.tables <= set(configurable.get("allowed_tables", TABLE_CATALOG))):
            return _rejected_sql("AST_REJECTED", guard.reason or "SQL 未通过 6 关 AST 安全护栏校验")
        params["sql"] = guard.rewritten_sql
        display_sql = _inline_sql_params(guard.rewritten_sql, params.get("params") or {})
    else:
        display_sql = None

    summary = str(task.get("summary") or task.get("question") or tool_name)
    result = await _execute_read(state, configurable, tool_name, params, display_sql, summary=summary)
    if tool_name == "hbase_lookup":
        fallback = await _retry_after_hbase_failure(state, configurable, result, summary)
        if fallback is not None:
            return fallback
    return result


async def repair_if_needed_node(state: QueryState, config: dict[str, Any]) -> dict[str, Any]:
    """Repair only recoverable errors, never permission denials, missing filters or empty data."""
    if state.get("strategy") != "model_sql":
        return {}
    configurable = (config or {}).get("configurable") or {}
    if state.get("sql_prepared") or configurable.get("reconcile_sources"):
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
    if not configurable.get("can_repair", lambda: True)():
        return {}
    _notify_trace(configurable, kind="guard", status="ok", title="护栏诊断：触发 SQL 自动修复",
                  detail=f"首次模型 SQL 遇到可修复问题：{reason[:180]}。仅修正语法/分组/排序，不改变口径与授权。")
    return await _generate_and_execute_model_sql(state, configurable, is_repair=True)


def _validate_realtime_completed(rows, window, metric, coverage, limitations):
    """Validate the unique completed window before deriving any measurement."""
    if len(rows) != 1:
        raise ValueError("未取得唯一的最新已完成窗口。")
    row = dict(rows[0])
    if not row.get("completed"):
        raise ValueError("当前窗口尚未完成，无法固定同期与预测时段。")
    day = str(row["date"])[:10]
    slot = int(row["slot"])
    if not (VALID_DATE_MIN <= day <= VALID_DATE_MAX) or not (1 <= slot <= 96):
        raise ValueError("实时窗口超出业务时间范围。")
    for key, label, actual in (("date", "日期", day), ("slot", "时段", slot)):
        requested = window.get("requested_" + key)
        if requested is not None and str(actual) != str(requested):
            raise ValueError(f"最新完整实时窗口为 {day} {slot_to_time_label(slot)}（第 {slot} 段），"
                             f"与指定{label}不符，不能用历史表替代实时读数。")

    expected_start = datetime.fromisoformat(day).replace(tzinfo=SHANGHAI_TZ) + timedelta(minutes=(slot - 1) * 15)
    expected_end = expected_start + timedelta(minutes=15)
    if (
        datetime.fromisoformat(str(row["window_start"])) != expected_start
        or datetime.fromisoformat(str(row["window_end"])) != expected_end
    ):
        raise ValueError("实时窗口的起止时间与上海业务时段不一致。")

    if metric == "energy_kwh" and row.get(metric) is None:
        load = safe_float(row.get("charge_load_kw"))
        if load is None or load < 0:
            raise ValueError("最新窗口缺少有效的负荷实测值，无法换算充电量。")
        row[metric] = round(load * 0.25, 4)
    eff_unit = _UNIT_BY_METRIC.get(metric, "kW")
    value = safe_float(row.get(metric))
    if value is None or value < 0 or (metric == "charge_load_kw" and row.get("unit") not in (None, "kW")):
        raise ValueError(f"最新窗口缺少有效的 {metric if eff_unit == '辆' else eff_unit} 实测值。")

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

    kind = "fixed_window" if window.get("requested_slot") else "latest_completed"
    window.clear()
    window.update(date=day, slot=slot, window_kind=kind, stream_state=stream_state,
                  window_start=expected_start.isoformat(), window_end=expected_end.isoformat(),
                  timezone="Asia/Shanghai", completed=True, stale=stale,
                  **{k: row.get(k) for k in ("live_state", "finalization", "run_id")})
    coverage.update(grid_count=int(grid_cnt), observed_count=int(obs), missing_count=int(grid_cnt) - int(obs))
    return [row], eff_unit


def _validate_multi_day_history(rows, window, params, metric, details, coverage):
    start, end = (date.fromisoformat(str(params["params"][k])[:10]) for k in ("start_date", "end_date"))
    expected_days = {(start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1)}
    returned_days = {str(r.get("date"))[:10] for r in rows}
    if returned_days != expected_days:
        raise ValueError("历史日期不全，无法按指定天数比较。")

    expected_slot = window.get("slot")
    if expected_slot is not None and any(r.get("slot") != expected_slot for r in rows):
        raise ValueError("历史时段错位，无法按同一时段比较。")

    if details:
        if len({(str(r.get("date"))[:10], r.get("grid_id")) for r in rows}) != len(rows):
            raise ValueError("同一日期与网格出现重复观测。")
        mcol = _HISTORY_METRICS[metric].missing_col
        if expected_slot is not None and any(not r.get("grid_id") or r.get(mcol) not in (0, 1) for r in rows):
            raise ValueError("网格编号或缺测标记不完整。")
    else:
        if len(rows) != len(expected_days) or any(r.get("record_count") != r.get("grid_count") for r in rows):
            raise ValueError("同期汇总包含重复记录。")
        for r in rows:
            obs = r.get("observed_count")
            gcnt = r.get("grid_count")
            val = r.get(metric)
            if obs is None or gcnt is None or not (0 < int(obs) <= int(gcnt)) or val is None:
                raise ValueError("存在整段缺测，不能以零代替缺测。")
        coverage["observed_by_day"] = {str(r["date"])[:10]: int(r["observed_count"]) for r in rows}

    coverage.update(start_date=min(expected_days), end_date=max(expected_days), days=len(expected_days), metric=metric)


def _forecast_batch(rows, window, res, *, published):
    first = rows[0]
    model = first.get("model_name") or (None if published else res.get("model_name"))
    issued, batch = first.get("issued_at"), first.get("batch_id")
    if published and (not all((model, issued, batch)) or any(r.get("issued_at") != issued for r in rows)):
        raise ValueError("预测缺少可核实的模型或批次，或混入多个发布批次。")
    experiment = window.get("experiment") or first.get("experiment") or "rolling"
    known = {"lightgbm_day_ahead": "blind", "lightgbm_rolling": "rolling"}
    if (known.get(model, experiment) != experiment or any(
            r.get("experiment", experiment) != experiment or r.get("batch_id") != batch
            or r.get("model_name", None if published else model) != model
            or published and r.get("placeholder") for r in rows)):
        raise ValueError("预测实验、模型或批次与请求不一致。")
    window.update(experiment=experiment, model_name=model, batch_id=batch)
    if published:
        window["issued_at"] = issued
    return model, experiment


def _validate_published_forecast(rows, window, res, coverage):
    if res.get("placeholder") or res.get("baseline_note") or res.get("mode") == "placeholder":
        raise ValueError("当前仅有替代基线，无法据此判定已发布的过载或排队风险。")

    # Never expose backtest values when issuing a prediction.
    sanitized = [{k: v for k, v in row.items() if k not in ("actual_kw", "error_kw")} for row in rows]
    targets = set(window.get("target_slots") or [])
    target_date = str(window.get("date") or window.get("target_date") or "")
    if any(str(r.get("target_date") or "")[:10] != target_date or r.get("target_slot") not in targets for r in sanitized):
        raise ValueError("预测时段与目标窗口错位。")
    if {r["target_slot"] for r in sanitized} != targets:
        raise ValueError("预测未覆盖全部目标时段。")
    if len({(r.get("grid_id"), r.get("target_slot")) for r in sanitized}) != len(sanitized):
        raise ValueError("同一预测时段和网格存在重复记录。")

    model, _ = _forecast_batch(sanitized, window, res, published=True)
    issued, batch = window["issued_at"], window["batch_id"]
    target_list = list(window.get("target_slots") or [])
    if any(r.get("horizon") != target_list.index(r["target_slot"]) + 1 for r in sanitized):
        raise ValueError("发布步长与请求的预测范围不匹配。")

    if window.get("issued_before"):
        end_dt = datetime.fromisoformat(str(window["issued_before"]))
        issued_dt = datetime.fromisoformat(str(issued))
        if not (end_dt - timedelta(minutes=15) <= issued_dt <= end_dt):
            raise ValueError("预测发布时间与滚动预测的起算窗口不一致。")

    coverage.update(model=model, issued_at=issued, batch_id=batch, grid_count=len({r["grid_id"] for r in sanitized}),
                    has_queue_fields=any(r.get("predicted_charging_veh_count") is not None and r.get("pile_count") is not None
                                         for r in sanitized))
    for key in ("overload_threshold", "queue_threshold"):
        values = {r[key] for r in sanitized if r.get(key) is not None}
        coverage[key] = values.pop() if len(values) == 1 else None
    return sanitized


def _validate_curve(rows, window, scope, coverage, limitations, *, grid):
    """Street and grid curves share date, unique slot, gap and NULL handling."""
    day = str(window.get("date") or "")[:10]
    if grid and not (day and scope.get("grid_id")):
        raise ValueError("网格分时曲线缺少日期或网格编号。")
    by_slot = {}
    for row in rows:
        if grid and (row.get("grid_id") != scope["grid_id"] or not row.get("date")):
            raise ValueError("网格分时曲线日期或网格编号与请求不一致。")
        if day and row.get("date") and str(row["date"])[:10] != day:
            raise ValueError("点查日期与请求不一致。")
        slot = _safe_int(row.get("slot"))
        if slot is None or not 1 <= slot <= 96 or slot in by_slot:
            raise ValueError("曲线出现重复或无效时段，无法可靠汇总。")
        by_slot[slot] = row

    missing = [n for n in range(1, 97) if by_slot.get(n, {}).get("charge_load_kw") is None]
    if len(missing) == 96:
        raise ValueError("全天负荷均缺测，无法计算日均或峰值。")
    coverage.update(rows=len(rows), 时段数=len(rows), 图表时段数=96, 无负荷记录的时段=missing)
    if missing:
        limitations.append(f"有 {len(missing)} 个时段无负荷记录，已保留空值，未按零填充。")
    if grid:
        coverage["missing_count"] = flagged = sum(r.get("missing_power") == 1 for r in rows)
        unknown = sum(r.get("missing_power") not in (0, 1) for r in rows)
        if flagged:
            limitations.append(f"该网格有 {flagged} 个时段网侧缺测。")
        if unknown:
            limitations.append(f"{unknown} 个时段缺少有效缺测标记，未当作实测。")
        if len(rows) < 96:
            coverage["missing_keys"] = 96 - len(rows)
            limitations.append(f"有 {96 - len(rows)} 个时段未返回对应记录，不能推断为实测缺测。")
    else:
        partial = sorted(n for n, r in by_slot.items() if r.get("missing_count") or r.get("missing_power"))
        coverage["部分网格缺测的时段"] = partial
        if partial:
            limitations.append(f"第 {', '.join(map(str, partial))} 段存在网格缺测，汇总仅含有效观测。")
        if not any("missing_count" in r or "missing_power" in r for r in rows):
            limitations.append("来源未提供网格缺测标记，时段齐全不代表网格观测完整。")
    return [by_slot.get(n, dict(scope, slot=n, date=day, charge_load_kw=None)) for n in range(1, 97)]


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


def _record_aggregate_coverage(rows: list[dict], window: dict, coverage: dict, limitations: list, metric) -> None:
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
                raise ValueError("有效样本数与网格时段数不符。")
            observed += valid
            total += count
        if metric == "charge_load_kw":
            coverage.update(observed_count=observed, expected_count=total, missing_count=total - observed)
        else:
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


def _inspect_ranking(rows: list[dict], spec: dict, metric: str, coverage: dict, limitations: list[str]) -> None:
    """Inspect each contiguous partition, including expected groups with no valid readings."""
    limit = spec["top_n"]
    partition = (spec.get("partition_by") or [None])[0]
    counts = {}
    if partition == "date":
        start, end = map(date.fromisoformat, spec.get("date_range") or [spec["date"]] * 2)
        counts = {(start + timedelta(days=i)).isoformat(): 0 for i in range((end - start).days + 1)}
    elif partition == "district":
        counts = dict.fromkeys([spec["district"]] if spec.get("district") else SHANGHAI_DISTRICTS, 0)
    fields = spec["group_by"]
    if partition:
        fields = [k for k in ("district", "street", "grid_id") if k in fields]
    previous = ""
    for key, members in groupby(rows, key=lambda r: str(r[partition]) if partition else ""):
        group = list(members)
        if partition:
            if key not in counts or key <= previous:
                raise ValueError("排名分区超出范围、重复或顺序错误。")
            counts[key] = len(group)
            previous = key
            for rank, row in enumerate(group, 1):
                if type(row.get("group_rank")) is not int or row["group_rank"] != rank:
                    raise ValueError("组内名次缺失、重复或不连续。")
                if ("district" in row and row["district"] not in SHANGHAI_DISTRICTS
                        or "street" in row and (not isinstance(row["street"], str) or not row["street"].strip())
                        or "grid_id" in row and not re.fullmatch(r"\d+_\d+", str(row["grid_id"]))):
                    raise ValueError("排名地区或网格标识无效。")
        if len(group) > limit or any(r.get(metric) is None for r in group):
            raise ValueError("排名数量超出请求或指标缺失。")
        keys = [tuple(r[k] for k in fields) for r in group]
        if len(set(keys)) != len(keys) or any(None in k for k in keys):
            raise ValueError("排名对象重复或缺少分组键。")
        values = [safe_float(r[metric]) for r in group]
        if None in values or values != sorted(values, reverse=spec["direction"] == "DESC"):
            raise ValueError("返回的排名顺序或数值无法核实。")
        if partition and any(values[i] == values[i - 1] and keys[i] < keys[i - 1] for i in range(1, len(group))):
            raise ValueError("组内并列名次未按实体标识排序。")
        if not partition and len(group) < limit:
            limitations.append(f"请求前 {limit} 名，实际只有 {len(group)} 个对象有记录。")
    if partition:
        coverage.update(group_counts=counts, short_groups={k: n for k, n in counts.items() if n < limit},
                        missing_groups=[k for k, n in counts.items() if not n])


def _project_hbase_area_rows(
    goal: str,
    params: dict[str, Any],
    rows: list[dict[str, Any]],
    confirmed: dict[str, Any],
    metric: str,
) -> list[dict[str, Any]]:
    """Project new area/city projections to the same columns the SQL compiler emits."""
    lookup = str(params.get("lookup_type") or "")
    if lookup not in ("city_15min", "district_15min", "city_daily", "district_daily"):
        return rows
    if goal == "curve":
        fields: tuple[str, ...] = ("slot", metric)
    elif goal == "district_point":
        # Fixed district points expose their key dimensions like the SQL path;
        # city points have no spatial key and return the scalar metric only.
        fields = ("date", "slot", "district", metric)
    elif goal == "city_point":
        fields = (metric,)
    elif goal in ("city_daily", "district_daily"):
        dims = tuple(k for k in (confirmed.get("group_by") or ()) if k in ("district",))
        fields = (*dims, metric)
    else:
        return rows
    return [{k: row.get(k) for k in dict.fromkeys(fields)} for row in rows]


def inspect_coverage_node(state: QueryState, config: dict[str, Any]) -> dict[str, Any]:
    """Node 4: Unified coverage inspection & standardized EvidenceRecord construction."""
    task = _as_dict(state.get("task"))
    task_id = str(task.get("task_id") or "query")
    turn_id = str(state.get("turn_id") or "turn")
    question = str(task.get("question") or "").strip()
    strategy = str(state.get("strategy") or "fallback")
    tool_name = state.get("tool_name") or SQL_TOOL_NAME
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
    for note in (state.get("source_note"), res.get("source_note")):
        if note and str(note) not in limitations:
            limitations.append(str(note))

    coverage: dict[str, Any] = {"rows": len(rows)}
    if res.get("stream_state"):
        window.update(stream_state=res["stream_state"], run_id=res.get("run_id"),
                      stale=res["stream_state"] == "stale")
    error = str(state.get("error") or res.get("error") or "")
    error_code = str(state.get("error_code") or "")
    error_kind = str(state.get("error_kind") or res.get("error_kind") or "")
    # Determine baseline status
    if state.get("out_of_range"):
        status = "out_of_range"
    elif error_code in ("INVALID_TASK", "FORBIDDEN_QUERY", "SCOPE_MISMATCH", "MISSING_SCOPE", "AST_REJECTED", "BIND_REJECTED", "EMPTY_SQL", "SQL_EXECUTION_ERROR"):
        status = "insufficient"
    elif error_code in ("LLM_UNAVAILABLE", "TIMEOUT", "UNAVAILABLE", "DATA_SOURCE_UNAVAILABLE"):
        status = "unavailable"
    else:
        raw_status = res.get("status") or "ok"
        if raw_status in ("ok", "empty"):
            status = "ok" if rows else "empty"
        else:
            status = "insufficient" if raw_status == "rejected" else "unavailable"

    if status == "empty" and semantic_summary.get("window_summary"):
        status, error_code = "insufficient", "INVALID_RESULT"
        error = "所选区间没有有效时段，无法核实汇总和峰谷。"
        coverage["observed_windows"] = 0

    # Coverage checks apply identically on every retrieval path.
    confirmed = semantic_summary.get("query_spec") or {}
    if (status == "ok" and rows) or (status == "empty" and confirmed.get("partition_by")):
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
                _record_aggregate_coverage(rows, window, coverage, limitations, metric)
            if semantic_summary.get("include_ties"):
                rows = [dict(row) for row in rows]
                totals = {int(row.pop("_ties", 0)) for row in rows}
                if totals != {len(rows)}:
                    raise ValueError("并列年份超出返回上限或记录不完整，无法核实完整结果。")
                coverage["tie_count"] = len(rows)
                if len(rows) > 1:
                    limitations.append(f"共有 {len(rows)} 个建设年份并列，按年份先后展示。")

            # 2. All-NULL single-row aggregate cleanup (never treat NULL as 0)
            missing_point = (confirmed.get("slot") is not None and confirmed.get("intent") == "aggregate"
                             and len(rows) == 1 and metric in rows[0] and rows[0][metric] is None)
            if not confirmed.get("partition_by") and strategy in ("semantic", "model_sql", "fallback") and (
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
                if not is_multi_cmp and any(
                        row.get(key) is not None and str(row[key]) != str(value)
                        for row in rows for key, value in scope.items()):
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
                    _inspect_ranking(rows, confirmed, metric, coverage, limitations)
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
                elif goal == "coverage":
                    start, end = semantic_summary["filters"]["date_range"]
                    coverage["days"] = (date.fromisoformat(end) - date.fromisoformat(start)).days
                    unit = ""
                elif goal in ("history", "details"):
                    _validate_multi_day_history(rows, window, params, metric, goal == "details", coverage)
                    # Equality of counts alone cannot prove equality of sets. A
                    # controlled fixture can attest that it built the same keys.
                    if (goal == "history" and res.get("mode") == "mock" and res.get("verified_same_keys") is True
                            and len(set(coverage["observed_by_day"].values())) == 1):
                        coverage["verified_same_keys"] = True
                elif goal == "forecast":
                    rows = _validate_published_forecast(rows, window, res, coverage)
                elif goal in ("curve", "grid_curve"):
                    rows = _validate_curve(rows, window, scope, coverage, limitations, grid=goal == "grid_curve")
                elif (hbase_validated := validate_hbase_result(
                        goal, rows, window, scope, metric, coverage, limitations, status)) is not None:
                    rows, status = hbase_validated
                elif goal in ("grid_latest", "street_daily", "grid_15min", "city_daily", "district_daily"):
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
                            # A scalar projection is independent of its physical source.
                            # Retain the validated key in scope/window and quality in coverage.
                            if not confirmed.get("group_by"):
                                district, street = rows[0].get("district"), rows[0].get("street")
                                if (isinstance(street, str) and district
                                        and district in get_default_street_cache().get_districts(street)):
                                    scope.update(district=district, street=street)
                                rows = [{metric: rows[0][metric]}]
                    elif target_date and any(r.get("date") and str(r["date"])[:10] != target_date for r in rows):
                        raise ValueError("点查日期与请求不一致。")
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
                        model_name, exp_mode = _forecast_batch(rows, window, res, published=False)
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
                    first = rows[0] if rows else {}
                    day = first.get("date") or window.get("requested_date")
                    slot = first.get("slot") if first.get("slot") is not None else window.get("requested_slot")
                    if day:
                        window["date"] = str(day)[:10]
                    if slot is not None:
                        window["slot"] = int(slot)
                    window.update({k: str(first[k]) for k in ("window_start", "window_end") if first.get(k)})
                    if res.get("stale") or first.get("stale"):
                        window["stale"] = True
                        limitations.append("实时统计已过期（stale），仅显示最后一次观测。")
                if status == "ok" and rows:
                    rows = _project_hbase_area_rows(goal, params, rows, confirmed, metric)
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
    raw_engine = res.get("engine") or (trace_list[-1].get("engine") if trace_list else None) or (
        expected_source if actual_source != "未执行" else None
    )
    actual_engine = str(raw_engine).lower() if str(raw_engine or "").lower() in {
        "mysql", "hive", "hbase", "realtime", "forecast",
    } else None

    if trace_list:
        final_trace = dict(trace_list[-1])
        if actual_engine and not final_trace.get("engine"):
            final_trace["engine"] = actual_engine
        if error:
            final_trace["summary"] = error
        trace_list[-1] = final_trace
    else:
        final_trace = _query_trace(state, tool_name, res, params, rows, actual_engine, actual_source,
                                   display_sql, error or f"返回 {len(rows)} 行")
        trace_list.append(final_trace)
    final_trace["status"] = "skipped" if status == "out_of_range" else (status if status in ("ok", "empty") else "failed")

    if semantic_summary:
        semantic_summary["certified"] = certified
    evidence = EvidenceRecord(
        evidence_id=f"{turn_id}.{task_id}", task_id=task_id, question=question,
        expected_source=expected_source, required_source=task.get("required_source"), actual_source=actual_source,
        engine=actual_engine, mode=mode, strategy=strategy, certified=certified, method=task.get("action") or tool_name,
        scope=scope, window=window, coverage=coverage, unit=unit, metric=metric, sql=display_sql, status=status,
        error=error, error_code=error_code, error_kind=error_kind, limitations=limitations, rows=rows,
        data_time=str(data_time) if data_time is not None else None, semantic=semantic_summary,
        trace=final_trace, traces=trace_list, route=state.get("route_decision"),
    )
    return dict(rows=rows, error=error, error_code=error_code, error_kind=error_kind, unit=unit, window=window,
                semantic_summary=semantic_summary, evidence=evidence, trace=trace_list)


def _build_diagnostic_query(
    explicit_goal: str,
    scope: dict[str, str],
    extra: dict[str, Any],
    slots: ExtractedSlots,
):
    """Only the closed fault and gap workflows can select these templates."""
    target_date = str(extra.get("date") or slots.data_date or VALID_DATE_MAX)[:10]
    window = {"date": target_date}
    if explicit_goal in FAULT_GOALS:
        slot_from, slot_to = extra["slot_window"]
        base_start, base_end = extra["baseline_start"], extra["baseline_end"]
        days = (date.fromisoformat(base_end) - date.fromisoformat(base_start)).days + 1
        window.update(slot_window=[slot_from, slot_to], baseline_start=base_start,
                      baseline_end=base_end, baseline_days=days)

    tables, grain = ["dws_panel"], "slot"
    region = {key: scope[key] for key in ("district", "street", "grid_id") if scope.get(key)}
    region_params = {f"scope_{key}": value for key, value in region.items()}
    local_filters = " AND ".join(f"g.{key} = :scope_{key}" for key in region)
    local_where = f" AND {local_filters}" if local_filters else ""

    if explicit_goal == "fault_actual":
        if local_filters:
            sql = (
                "SELECT p.slot AS slot, SUM(CASE WHEN p.missing_power = 0 THEN p.charge_load_kw END) AS charge_load_kw "
                "FROM dws_panel AS p JOIN dim_grid AS g ON p.grid_id = g.grid_id "
                "WHERE p.date = :p1 AND p.slot BETWEEN :p2 AND :p3" + local_where +
                " GROUP BY p.slot ORDER BY p.slot ASC LIMIT 100"
            )
            params = {"p1": target_date, "p2": slot_from, "p3": slot_to, **region_params}
            tables = ["dws_panel", "dim_grid"]
        else:
            sql = (
                "SELECT slot, SUM(CASE WHEN missing_power = 0 THEN charge_load_kw END) AS charge_load_kw "
                "FROM dws_panel WHERE date = :p1 AND slot BETWEEN :p2 AND :p3 "
                "GROUP BY slot ORDER BY slot ASC LIMIT 100"
            )
            params = {"p1": target_date, "p2": slot_from, "p3": slot_to}
        metric, unit = "charge_load_kw", "kW"
        if not local_filters:
            tables = ["dws_panel"]
    elif explicit_goal == "fault_baseline":
        if local_filters:
            sql = (
                "SELECT sub.slot AS slot, AVG(sub.slot_load_kw) AS baseline_load_kw, "
                "COUNT(sub.slot_load_kw) AS baseline_days "
                "FROM (SELECT p.date AS date, p.slot AS slot, "
                "SUM(CASE WHEN p.missing_power = 0 THEN p.charge_load_kw END) AS slot_load_kw "
                "FROM dws_panel AS p JOIN dim_grid AS g ON p.grid_id = g.grid_id "
                "WHERE p.date BETWEEN :p1 AND :p2 AND p.slot BETWEEN :p3 AND :p4" + local_where +
                " GROUP BY p.date, p.slot) AS sub "
                "GROUP BY sub.slot ORDER BY sub.slot ASC LIMIT 100"
            )
            params = {"p1": base_start, "p2": base_end, "p3": slot_from, "p4": slot_to, **region_params}
            tables = ["dws_panel", "dim_grid"]
        else:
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
        metric, unit = "baseline_load_kw", "kW"
        if not local_filters:
            tables = ["dws_panel"]
    elif explicit_goal == "fault_slots":
        # Only the published incident has a matching all-grid numerator; local
        # scopes use their own dim_grid denominator and never borrow citywide numerators.
        # The same rows also carry attribution columns computed from a per-grid/
        # per-slot baseline subquery, so no extra read is needed for the why analysis.
        audit = ""
        params = {"p1": target_date, "p2": slot_from, "p3": slot_to,
                  "p5": base_start, "p6": base_end, "p7": days, **region_params}
        tables = ["dws_panel", "dim_grid"]
        if not local_filters and target_date == "2026-09-07" and (slot_from, slot_to) == (69, 80):
            audit = (
                ", (SELECT numerator FROM ads_quality WHERE date = :p1 AND metric_key = :p4) AS full_missing_count"
                ", (SELECT denominator FROM ads_quality WHERE date = :p1 AND metric_key = :p4) AS full_positions"
            )
            params["p4"] = "outage_missing_rate_all_observed"
            tables.append("ads_quality")
        valid = "p.missing_power = 0 AND p.charge_load_kw IS NOT NULL"
        valid2 = "p2.missing_power = 0 AND p2.charge_load_kw IS NOT NULL"
        baseline_filter = local_where.replace("g.", "g2.")
        baseline_from = (
            "FROM dws_panel AS p2 JOIN dim_grid AS g2 ON p2.grid_id = g2.grid_id "
            if local_filters else "FROM dws_panel AS p2 "
        )
        outer_from = (
            "FROM dws_panel AS p JOIN dim_grid AS g ON p.grid_id = g.grid_id "
            if local_filters else "FROM dws_panel AS p "
        )
        full_count = (
            f"(SELECT COUNT(*) FROM dim_grid AS dg WHERE {local_filters.replace('g.', 'dg.')})"
            if local_filters else "(SELECT COUNT(*) FROM dim_grid)"
        )
        baseline_cell = (
            "SELECT p2.grid_id AS grid_id, p2.slot AS slot, "
            f"AVG(CASE WHEN {valid2} THEN p2.charge_load_kw END) AS baseline_cell_kw, "
            f"COUNT(DISTINCT CASE WHEN {valid2} THEN p2.date END) AS baseline_valid_days "
            + baseline_from +
            "WHERE p2.date BETWEEN :p5 AND :p6 AND p2.slot BETWEEN :p2 AND :p3" + baseline_filter +
            " GROUP BY p2.grid_id, p2.slot"
        )
        sql = (
            "SELECT p.slot AS slot, "
            f"SUM(CASE WHEN {valid} THEN 0 ELSE 1 END) AS missing_power_count, "
            "COUNT(*) AS total_grid_slots, "
            f"{full_count} AS full_grid_count{audit}, "
            f"SUM(CASE WHEN {valid} THEN p.charge_load_kw ELSE 0 END) AS observed_load_kw, "
            f"SUM(CASE WHEN {valid} THEN 0 WHEN b.baseline_cell_kw IS NOT NULL THEN b.baseline_cell_kw ELSE 0 END) AS missing_fill_kw, "
            f"SUM(CASE WHEN {valid} THEN 0 WHEN b.baseline_cell_kw IS NOT NULL THEN 1 ELSE 0 END) AS missing_fill_cells, "
            "SUM(CASE WHEN b.baseline_cell_kw IS NOT NULL THEN b.baseline_cell_kw ELSE 0 END) AS baseline_cell_total_kw, "
            "SUM(CASE WHEN b.baseline_cell_kw IS NOT NULL THEN 1 ELSE 0 END) AS baseline_cell_count, "
            f"SUM(CASE WHEN {valid} AND b.baseline_cell_kw IS NOT NULL THEN p.charge_load_kw ELSE 0 END) AS comparable_observed_kw, "
            "SUM(CASE WHEN b.baseline_cell_kw IS NOT NULL THEN b.baseline_cell_kw ELSE 0 END) AS comparable_baseline_kw, "
            f"SUM(CASE WHEN {valid} AND b.baseline_valid_days = :p7 THEN p.charge_load_kw ELSE 0 END) AS common_target_kw, "
            f"SUM(CASE WHEN {valid} AND b.baseline_valid_days = :p7 THEN b.baseline_cell_kw ELSE 0 END) AS common_baseline_kw, "
            f"SUM(CASE WHEN {valid} AND b.baseline_valid_days = :p7 THEN 1 ELSE 0 END) AS common_cell_count, "
            "SUM(:p7 - COALESCE(b.baseline_valid_days, 0)) AS baseline_missing_days_sum "
            + outer_from +
            f"LEFT JOIN ({baseline_cell}) AS b ON p.grid_id = b.grid_id AND p.slot = b.slot "
            "WHERE p.date = :p1 AND p.slot BETWEEN :p2 AND :p3" + local_where +
            " GROUP BY p.slot ORDER BY p.slot ASC LIMIT 100"
        )
        metric, unit = "missing_power_count", "条"
    elif explicit_goal == "fault_districts":
        district_where = f" AND {local_filters}" if local_filters else ""
        # Citywide keeps the district ranking. Local scopes drill into the next
        # useful contribution level instead of returning a one-row district list.
        if scope.get("grid_id") or scope.get("street"):
            area_expr, level = "g.grid_id", "grid"
        elif scope.get("district"):
            area_expr = "CASE WHEN g.street IS NULL OR g.street = '' THEN g.grid_id ELSE g.street END"
            level = "street"
        else:
            area_expr, level = "g.district", "district"
        # Keep the real district column for bound-scope validation; the
        # contributor column carries the requested drill-down level.
        sql = (
            "SELECT g.district AS district, "
            f"{area_expr} AS contributor, '{level}' AS area_level, "
            "SUM(CASE WHEN p.date = :p1 AND p.missing_power = 0 THEN p.charge_load_kw END) / :p6 AS actual_window_load_kw, "
            "SUM(CASE WHEN p.date BETWEEN :p2 AND :p3 AND p.missing_power = 0 THEN p.charge_load_kw END) "
            "/ :p7 AS baseline_window_load_kw, "
            "SUM(CASE WHEN p.date = :p1 AND (p.missing_power = 1 OR p.charge_load_kw IS NULL "
            "OR p.missing_power IS NULL) THEN 1 ELSE 0 END) AS missing_power_count "
            "FROM dws_panel AS p JOIN dim_grid AS g ON p.grid_id = g.grid_id "
            "WHERE p.date BETWEEN :p2 AND :p1 AND p.slot BETWEEN :p4 AND :p5" + district_where +
            f" GROUP BY g.district, {area_expr} ORDER BY missing_power_count DESC LIMIT 50"
        )
        count = slot_to - slot_from + 1
        params = {"p1": target_date, "p2": base_start, "p3": base_end, "p4": slot_from, "p5": slot_to,
                  "p6": count, "p7": count * days, **region_params}
        metric, unit, tables, grain = "missing_power_count", "条", ["dws_panel", "dim_grid"], level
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
        metric, unit, tables, grain = "gap_score", "score", ["ads_grid_gap", "dim_grid"], "grid"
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
    else:
        raise ValueError("未知诊断类型。")

    semantic = dict(metrics=[dict(key=metric, label=metric, formula=explicit_goal, unit=unit)],
                    filters={**scope, **window}, grain=grain, tables=tables, certified=True)
    return window, dict(sql=sql, params=params, limit=500, method="template"), semantic


__all__ = [
    "ENGINES",
    "build_multi_day_history_sql",
    "prepare_read",
    "bind_route",
    "execute_or_generate_node",
    "inspect_coverage_node",
    "repair_if_needed_node",
    "select_strategy_node",
]
