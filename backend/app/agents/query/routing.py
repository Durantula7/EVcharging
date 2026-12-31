"""Lightweight enterprise routing kernel for a single validated read.

Routing is split into four explicit layers:

1. Authority: authorized sources/tables, explicit required/preferred/excluded source.
2. Capability: point/curve shapes for HBase, channel boundaries (realtime/forecast).
3. Proof & health: coverage manifests and lazy connectivity checks.
4. Cost: deterministic estimated latency for SQL candidates, optionally blended
   with recent real read telemetry. No query is issued to test a candidate.

Every decision is explainable through ``plan["route_decision"]`` and never
depends on the model choosing physical engines.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import date
import math
import threading
from typing import Any

from app.agents.lexicon import VALID_DATE_MAX
from app.agents.runtime.execution import ALL_SOURCES, SourceConstraint
from app.agents.tools import SQL_TOOL_NAME
from app.data_sources.coverage import snapshot


_SNAPSHOT = {"energy_kwh", "avg_charge_load_kw", "load_ratio", "avg_veh_count",
             "avg_charging_veh_count", "pile_count", "capacity_kw"}
_SLOT = {"charge_load_kw", "veh_count", "charging_veh_count", "energy_kwh", "load_ratio", "capacity_kw"}

# Rows per day by scope for the main serving tables: city, district, street, grid.
# These are planning priors, not exact statistics.
_TABLE_ROWS: dict[str, tuple[int, int, int, int]] = {
    "dws_panel": (5000, 313, 40, 1),
    "ads_grid_heatmap": (28110, 1757, 124, 1),
    "ads_grid_gap": (28110, 1757, 124, 1),
    "ads_street_daily": (226, 14, 1, 1),
    "ads_district_supply": (16, 1, 1, 1),
    "ads_kpi": (1, 1, 1, 1),
    "ads_quality": (12, 12, 12, 12),
    "ads_pile_structure": (4, 4, 4, 4),
    "dim_grid": (28110, 1757, 124, 1),
    "dim_pile_info": (144000, 9000, 700, 25),
    "dim_station_info": (8000, 500, 40, 2),
    "dim_grid_pile_profile": (112000, 7000, 500, 4),
}
# Narrower rows are cheaper to scan; normalise them to a dws_panel-row-equivalent.
_TABLE_WIDTH: dict[str, float] = {
    "dws_panel": 1.0,
    "ads_grid_heatmap": 0.40,
    "ads_grid_gap": 0.30,
    "ads_street_daily": 0.35,
    "ads_district_supply": 0.35,
    "ads_kpi": 0.35,
    "ads_quality": 0.50,
    "ads_pile_structure": 0.35,
    "dim_grid": 0.30,
    "dim_pile_info": 0.45,
    "dim_station_info": 0.35,
    "dim_grid_pile_profile": 0.30,
}


@dataclass(frozen=True)
class RoutePolicy:
    """Cost coefficients (milliseconds). Override per turn via ``cfg["routing"]``."""

    mysql_base_ms: float = 90.0
    mysql_row_ms: float = 0.0022
    mysql_join_ms: float = 1200.0
    mysql_custom_sql_ms: float = 250.0
    hive_base_ms: float = 5200.0
    hive_row_ms: float = 0.00020
    hive_join_ms: float = 300.0
    hive_custom_sql_ms: float = 600.0
    hbase_point_ms: float = 45.0
    hbase_curve_ms: float = 75.0
    telemetry_weight: float = 0.5
    telemetry_min_samples: int = 2
    preferred_tie_break: tuple[str, ...] = ("mysql", "hive", "hbase")


DEFAULT_POLICY = RoutePolicy()


@dataclass
class _EngineStats:
    samples: dict[str, deque[float]] = field(default_factory=dict)


class LatencyRegistry:
    """Small bounded in-process telemetry registry (median latency per engine class)."""

    def __init__(self, max_samples: int = 16) -> None:
        self.max_samples = max_samples
        self._lock = threading.Lock()
        self._engines: dict[str, _EngineStats] = {}

    def record(self, engine: str, elapsed_ms: float, workload: str = "sql") -> None:
        if not engine or not math.isfinite(elapsed_ms) or elapsed_ms <= 0:
            return
        key = "hbase" if engine == "hbase" else workload
        with self._lock:
            stats = self._engines.setdefault(engine, _EngineStats())
            bucket = stats.samples.setdefault(key, deque(maxlen=self.max_samples))
            bucket.append(float(elapsed_ms))

    def estimate(self, engine: str, workload: str = "sql") -> float | None:
        key = "hbase" if engine == "hbase" else workload
        with self._lock:
            bucket = self._engines.get(engine, _EngineStats()).samples.get(key)
            if not bucket or len(bucket) < 2:
                return None
            values = sorted(bucket)
            mid = len(values) // 2
            return values[mid] if len(values) % 2 else (values[mid - 1] + values[mid]) / 2

    def reset(self, engine: str | None = None) -> None:
        with self._lock:
            if engine is None:
                self._engines.clear()
            else:
                self._engines.pop(engine, None)


LATENCY = LatencyRegistry()


def record_latency(engine: str, elapsed_ms: float, workload: str = "sql") -> None:
    LATENCY.record(engine, elapsed_ms, workload)


def point_kind(spec: dict) -> str | None:
    """Only a point or an unfiltered day curve can use the corresponding HBase key."""
    if spec.keys() & {"date_range", "slot_window", "threshold", "op", "count_of", "direction",
                      "top_n", "compare_districts", "street_keys"}:
        return None
    metric, groups, slot = spec.get("metric"), spec.get("group_by") or [], spec.get("slot")
    if groups == ["slot"] and slot is None and metric == "charge_load_kw":
        if spec.get("grid_id") and spec.get("date"):
            return "grid_15min"
        if spec.get("street"):
            return "street_15min"
    if spec.get("intent", "aggregate") != "aggregate":
        return None
    if spec.get("grid_id") and groups in ([], ["grid_id"]):
        if slot and spec.get("date") and metric in _SLOT:
            return "grid_15min"
        if not slot and spec.get("date", VALID_DATE_MAX) == VALID_DATE_MAX and metric in _SNAPSHOT:
            return "grid_latest"
    if (spec.get("street") and not spec.get("grid_id") and not slot and metric == "energy_kwh"
            and groups in ([], ["street"], ["district", "street"])):
        return "street_daily"
    return None


def _point(plan: dict, kind: str) -> None:
    scope, window = plan["scope"], plan["window"]
    day, slot = window.setdefault("date", VALID_DATE_MAX), window.get("slot")
    params = {"lookup_type": kind, **scope}
    if kind == "grid_latest":
        params["rowkey"] = scope["grid_id"]
    else:
        params["date"] = day
        key = scope["grid_id"] if kind == "grid_15min" else f'{scope["district"]}|{scope["street"]}'
        if kind == "street_daily":
            params["rowkey"] = f"{key}|{day}"
        elif slot:
            params.update(slot=slot, rowkey=f"{key}|{day}|{slot:02d}")
        else:
            params["row_prefix"] = f"{key}|{day}|"
    goal = {"street_15min": "curve", "grid_15min": "grid_15min" if slot else "grid_curve"}.get(kind, kind)
    plan.update(strategy="tool_lookup", tool_name="hbase_lookup", params=params, sql=None, display_sql=None,
                goal=goal, expected_source="hbase")


def _policy(cfg: dict) -> RoutePolicy:
    raw = cfg.get("routing")
    if isinstance(raw, RoutePolicy):
        return raw
    if isinstance(raw, dict):
        known = {k: v for k, v in raw.items() if k in RoutePolicy.__dataclass_fields__}
        try:
            return RoutePolicy(**known)
        except TypeError:
            return DEFAULT_POLICY
    return DEFAULT_POLICY


def _days(filters: dict, spec: dict, window: dict) -> int:
    date_range = filters.get("date_range") or spec.get("date_range") or window.get("date_range")
    if isinstance(date_range, (list, tuple)) and len(date_range) == 2:
        try:
            start, end = (date.fromisoformat(str(v)[:10]) for v in date_range)
            return max(1, (end - start).days + 1)
        except ValueError:
            pass
    return 1


def _scope_level(filters: dict, spec: dict, tables: set[str]) -> tuple[str, int]:
    grid = filters.get("grid_id") or spec.get("grid_id")
    street = filters.get("street") or spec.get("street")
    district = filters.get("district") or spec.get("district")
    compare = filters.get("compare_districts") or spec.get("compare_districts")
    if grid:
        return "grid", 1
    if street:
        return "street", 1
    if compare and isinstance(compare, (list, tuple)):
        return "district", max(1, len(compare))
    if district:
        return "district", 1
    return "city", 1


def _estimated_rows(filters: dict, spec: dict, window: dict, tables: list[str], goal: str,
                    *, window_summary: bool = False) -> dict[str, Any]:
    days = _days(filters, spec, window)
    level, multiplier = _scope_level(filters, spec, set(tables))
    slot = filters.get("slot") if filters.get("slot") is not None else spec.get("slot")
    slot_window = filters.get("slot_window") or spec.get("slot_window") or window.get("slot_window")
    group_by = list(spec.get("group_by") or [])
    grain = str(spec.get("grain") or "")
    if isinstance(slot_window, (list, tuple)) and len(slot_window) == 2:
        slots = max(1, int(slot_window[1]) - int(slot_window[0]) + 1)
    elif slot is not None:
        slots = 1
    elif "slot" in group_by or "slot" in grain or window_summary:
        slots = 96
    else:
        slots = 1
    rows = 0
    for table in tables or ["dws_panel"]:
        city, district, street, grid = _TABLE_ROWS.get(table, (5000, 313, 40, 1))
        units = {"city": city, "district": district, "street": street, "grid": grid}[level] * multiplier
        table_slots = slots if table in ("dws_panel", "dim_pile_info", "dim_grid") or table.startswith("dws_") else 1
        rows += max(1, units) * table_slots * days
    weights = [_TABLE_WIDTH.get(t, 0.5) for t in (tables or ["dws_panel"])]
    width = sum(weights) / len(weights) if weights else 0.5
    return {
        "estimated_rows": int(rows),
        "effective_rows": round(rows * width, 1),
        "days": days,
        "slots": slots,
        "scope_level": level,
        "scope_multiplier": multiplier,
        "join": len(tables) > 1,
        "width_factor": round(width, 3),
        "tables": list(tables),
        "goal": goal,
    }


def _estimate(engine: str, features: dict[str, Any], policy: RoutePolicy, *, custom_sql: bool) -> dict[str, Any]:
    rows = float(features["effective_rows"])
    join = bool(features["join"])
    if engine == "hbase":
        kind = features.get("point_kind")
        cost = policy.hbase_curve_ms if kind in ("street_15min", "grid_15min", "grid_curve") else policy.hbase_point_ms
        return {"cost_ms": round(cost, 1), "components": {"base_ms": round(cost, 1)}}
    if engine == "hive":
        base = policy.hive_base_ms
        row_cost = rows * policy.hive_row_ms
        join_cost = policy.hive_join_ms if join else 0.0
        custom_cost = policy.hive_custom_sql_ms if custom_sql else 0.0
        total = base + row_cost + join_cost + custom_cost
        return {
            "cost_ms": round(total, 1),
            "components": {"base_ms": round(base, 1), "scan_ms": round(row_cost, 1),
                           "join_ms": round(join_cost, 1), "custom_sql_ms": round(custom_cost, 1)},
        }
    base = policy.mysql_base_ms
    row_cost = rows * policy.mysql_row_ms
    join_cost = policy.mysql_join_ms if join else 0.0
    custom_cost = policy.mysql_custom_sql_ms if custom_sql else 0.0
    total = base + row_cost + join_cost + custom_cost
    return {
        "cost_ms": round(total, 1),
        "components": {"base_ms": round(base, 1), "scan_ms": round(row_cost, 1),
                       "join_ms": round(join_cost, 1), "custom_sql_ms": round(custom_cost, 1)},
    }


def _blend_observed(engine: str, estimated: float, policy: RoutePolicy) -> tuple[float, float | None]:
    observed = LATENCY.estimate(engine, "sql") if engine in ("mysql", "hive") else None
    if observed is None:
        return estimated, None
    blended = (1.0 - policy.telemetry_weight) * estimated + policy.telemetry_weight * observed
    return round(blended, 1), round(observed, 1)


def describe_route(decision: dict[str, Any] | None) -> str:
    """Short human-readable audit line for a route decision."""
    if not isinstance(decision, dict) or not decision.get("chosen"):
        return ""
    mode = {"explicit": "显式来源", "preferred": "偏好来源", "cost": "代价选择"}.get(decision.get("mode"), "选源")
    reason = decision.get("reason") or ""
    return f"{mode} {decision['chosen']}" + (f"：{reason}" if reason else "")


def route(plan: dict, task: dict, cfg: dict, tools: dict) -> None:
    """Apply authority first, then capability, proof and health, finally cost."""
    budget = cfg.get("budget")
    access = getattr(budget, "policy", cfg.get("access"))
    constraint = SourceConstraint(required=task.get("required_source"), preferred=task.get("preferred_source"),
                                  exclude=task.get("exclude_sources") or [])
    allowed = constraint.allowed() & getattr(access, "sources", ALL_SOURCES)
    if plan["tool_name"] != SQL_TOOL_NAME:
        if plan["expected_source"] not in allowed:
            raise ValueError("当前来源限制不允许读取该业务窗口。")
        decision = {"mode": "explicit", "chosen": plan["expected_source"], "reason_code": "capability_bound",
                    "reason": "该工具绑定固定业务通道", "candidates": [
                        {"engine": plan["expected_source"], "eligible": True, "chosen": True,
                         "reason_code": "capability_bound"}]}
        plan["route_decision"] = decision
        return

    semantic = plan["semantic_summary"]
    tables = list(dict.fromkeys(semantic["tables"]))
    if not set(tables) <= set(getattr(access, "tables", tables)) or not set(tables) <= set(cfg.get("allowed_tables", tables)):
        raise ValueError("该查询使用了未授权的业务表。")
    spec = semantic.get("query_spec") or {}
    reconcile = bool(cfg.get("reconcile_sources"))
    point = point_kind(spec) if plan["strategy"] == "semantic" and not reconcile else None
    explicit = constraint.required or task.get("source_hint")
    preferred = constraint.preferred
    history = plan["goal"] in ("history", "details")
    if explicit and explicit != "auto":
        plan["expected_source"] = explicit
    policy = _policy(cfg)
    ports = cfg.get("ports")
    manifest = None
    filters = {**plan["window"], **semantic.get("filters", {})}
    keys = {k: filters.get(k) for k in ("date", "date_range", "grid_id")}
    custom_sql = bool(plan.get("strategy") == "model_sql" or task.get("action") == "submit_read_query")
    features = _estimated_rows(filters, spec, plan.get("window") or {}, tables, str(plan.get("goal") or ""),
                               window_summary=bool(semantic.get("window_summary")))
    features["point_kind"] = point
    features["custom_sql"] = custom_sql

    # Build authority/capability candidate list. Explicit source is a hard constraint.
    if explicit and explicit != "auto":
        engine_names = [explicit]
    else:
        engine_names = ["mysql", "hive"] + (["hbase"] if point else [])
        if preferred:
            engine_names = [preferred, *[name for name in engine_names if name != preferred]]

    candidates: list[dict[str, Any]] = []
    eligible: dict[str, dict[str, Any]] = {}
    omitted = ""
    mock = getattr(ports, "mode", None) == "mock"
    for engine in dict.fromkeys(engine_names):
        if engine not in allowed or engine not in ("mysql", "hive", "hbase"):
            candidates.append({"engine": engine, "eligible": False, "reason_code": "not_allowed"})
            continue
        if engine == "hbase" and not point:
            candidates.append({"engine": engine, "eligible": False, "reason_code": "shape_unsupported"})
            if explicit == "hbase":
                raise ValueError("HBase 不支持该范围、指标或统计粒度。")
            continue
        proof_tables = list(semantic.get("proof_tables") or tables)
        is_optional = engine != explicit and engine != "mysql"
        if not mock:
            manifest = manifest or getattr(budget, "coverage", None) or snapshot()
            datasets = [point] if engine == "hbase" else proof_tables
            states = {manifest.status(engine, name, **keys) for name in datasets}
            if "uncovered" in states or (is_optional and states != {"verified"}):
                reason = "coverage_uncovered" if "uncovered" in states else "coverage_unverified"
                omitted = ("{} 的装载或覆盖校验未通过。".format(engine) if "uncovered" in states else
                           "{} 缺少该范围的覆盖证明。".format(engine))
                candidates.append({"engine": engine, "eligible": False, "reason_code": reason,
                                   "reason": omitted})
                continue
        cost_info = _estimate(engine, features, policy, custom_sql=custom_sql)
        cost_ms, observed = _blend_observed(engine, cost_info["cost_ms"], policy)
        record = {
            "engine": engine,
            "eligible": True,
            "cost_ms": cost_ms,
            "components": cost_info["components"],
            "observed_ms": observed,
            "reason_code": "eligible",
        }
        if engine == "hbase":
            record["lookup"] = point
        candidates.append(record)
        eligible[engine] = record

    if not eligible:
        if omitted:
            raise LookupError(omitted)
        raise ValueError("没有符合指定来源和权限的可用查询。")

    # Choose: explicit > preferred > lowest cost (with deterministic tie-break).
    mode = "cost"
    chosen = None
    reason_code = ""
    reason = ""
    if explicit and explicit != "auto":
        mode, reason_code, reason = "explicit", "explicit_source", "任务显式指定来源"
        chosen = explicit if explicit in eligible else None
    elif preferred and preferred in eligible:
        ready = True
        if preferred != "mysql" and preferred != explicit:
            tool = tools.get("hbase_lookup" if preferred == "hbase" else SQL_TOOL_NAME)
            if tool is None or tool.source_status(preferred) not in ("ready", "mock"):
                ready = False
                omitted = f"{preferred} 当前不可用。"
                eligible[preferred].update(eligible=False, reason_code="source_unavailable", reason=omitted)
                del eligible[preferred]
        if ready:
            mode, reason_code, reason = "preferred", "preferred_source", "任务偏好来源可用"
            chosen = preferred
    if chosen is None:
        ranking = sorted(
            eligible.values(),
            # A verified point/curve key on HBase is a specialised fast path:
            # SQL engines are compared by cost only when that path is ineligible.
            key=lambda item: (0 if item["engine"] == "hbase" else 1, item["cost_ms"],
                              policy.preferred_tie_break.index(item["engine"])
                              if item["engine"] in policy.preferred_tie_break else 99),
        )
        for candidate in ranking:
            engine = candidate["engine"]
            is_optional = engine != explicit and engine != "mysql"
            if is_optional:
                tool = tools.get("hbase_lookup" if engine == "hbase" else SQL_TOOL_NAME)
                if tool is None or tool.source_status(engine) not in ("ready", "mock"):
                    omitted = f"{engine} 当前不可用。"
                    candidate.update(eligible=False, reason_code="source_unavailable", reason=omitted)
                    continue
            chosen = engine
            reason_code = "lowest_cost" if mode == "cost" else "preferred_fallback"
            cheapest = ranking[0]["cost_ms"]
            if mode == "cost":
                rival = next((item for item in ranking if item["engine"] != engine), None)
                delta = f"，较 {rival['engine']} 预计 {rival['cost_ms']:g} ms" if rival else ""
                reason = f"预计 {candidate['cost_ms']:g} ms 为最低代价{delta}"
            else:
                reason = "偏好来源不可用，按代价选择可用来源"
            break
        if chosen is None:
            raise LookupError(omitted or "没有符合条件的可用查询。")

    for candidate in candidates:
        candidate["chosen"] = candidate.get("engine") == chosen
    winner = eligible.get(chosen) or next((c for c in candidates if c.get("engine") == chosen), {})
    if mode == "cost" and reason_code == "lowest_cost":
        winner["cost_ms"] = winner.get("cost_ms")
    decision = {
        "mode": mode,
        "chosen": chosen,
        "reason_code": reason_code,
        "reason": reason,
        "cost_ms": winner.get("cost_ms"),
        "features": features,
        "candidates": candidates,
    }
    plan["route_decision"] = decision
    if omitted and (preferred or history or (explicit and explicit != "auto" and explicit != chosen)):
        plan["source_note"] = f"{omitted}本次使用 {chosen}。"

    if chosen == "hbase":
        _point(plan, point)
    else:
        plan["params"]["engine"] = plan["expected_source"] = chosen


__all__ = [
    "DEFAULT_POLICY", "LATENCY", "LatencyRegistry", "RoutePolicy", "describe_route",
    "point_kind", "record_latency", "route",
]
