"""Lightweight enterprise routing kernel for a single validated read.

Routing is split into four explicit layers:

1. Authority: authorized sources/tables, explicit required/preferred/excluded source.
2. Capability: declarative HBase access paths, channel boundaries (realtime/forecast).
3. Proof & health: coverage manifests and lazy connectivity checks.
4. Cost: deterministic prior latency for every eligible candidate, optionally
   blended with recent real read telemetry for the same workload class and
   pressure/budget adjustments. Every candidate is ranked by score only; no
   engine has a fixed priority or policy offset.

Every decision is explainable through ``plan["route_decision"]`` and never
depends on the model choosing physical engines.
"""
from __future__ import annotations

from collections import defaultdict
import copy
from dataclasses import dataclass
from datetime import date
import hashlib
import json
import math
import threading
import time
from typing import Any

from app.agents.lexicon import VALID_DATE_MAX
from app.agents.query.access_paths import (
    HBaseAccessPath, access_path_by_id, compile_hbase_plan, resolve_access_path,
)
from app.agents.runtime.execution import ALL_SOURCES, SourceConstraint
from app.agents.tools import SQL_TOOL_NAME
from app.data_sources.coverage import snapshot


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
_SQL_COVERAGE_FIELDS = ("date", "date_range", "grid_id")
_WORKLOAD_BUCKETS: tuple[tuple[int, str], ...] = (
    (50_000, "tiny"), (500_000, "small"), (2_000_000, "medium"), (10_000_000, "large"),
)


@dataclass(frozen=True)
class RoutePolicy:
    """Cost coefficients (milliseconds). Override per turn via ``cfg["routing"]``."""

    mysql_base_ms: float = 90.0
    mysql_row_ms: float = 0.0022
    mysql_join_ms: float = 1200.0
    mysql_custom_sql_ms: float = 250.0
    # Calibrated for the local single-node Hive/Tez deployment: the fixed
    # session/job overhead dominates small historical scans, so Hive only wins
    # on large scans unless same-class telemetry proves it faster.
    hive_base_ms: float = 8000.0
    hive_row_ms: float = 0.00020
    hive_join_ms: float = 300.0
    hive_custom_sql_ms: float = 600.0
    hbase_point_ms: float = 70.0
    hbase_curve_ms: float = 90.0
    # First HBase access after process/source restart pays connection, ZooKeeper
    # and region lookup setup. Reused connections do not pay this again.
    hbase_cold_start_ms: float = 1200.0
    # JOIN overhead only approaches its full prior on million-row scans; a
    # single-key lookup join must not be priced like a large analytical join.
    join_cost_min_fraction: float = 0.08
    join_cost_full_rows: float = 1_000_000.0
    telemetry_weight: float = 0.5
    telemetry_min_samples: int = 2
    ewma_alpha: float = 0.3
    mysql_queue_ms: float = 250.0
    hive_queue_ms: float = 1500.0
    hbase_queue_ms: float = 80.0
    hive_pool_wait_ms: float = 1200.0
    # Used only when total scores are exactly equal; never an offset.
    preferred_tie_break: tuple[str, ...] = ("mysql", "hive", "hbase")


DEFAULT_POLICY = RoutePolicy()


@dataclass
class _Sample:
    ewma: float
    count: int = 1


class LatencyRegistry:
    """Bounded process-local EWMA of real observed latency per engine/workload."""

    def __init__(self, alpha: float = 0.3) -> None:
        self.alpha = alpha
        self._lock = threading.Lock()
        self._engines: dict[str, dict[str, _Sample]] = {}

    @staticmethod
    def _key(engine: str, workload: str) -> str:
        return workload

    def record(self, engine: str, elapsed_ms: float, workload: str = "sql") -> None:
        if not engine or not math.isfinite(elapsed_ms) or elapsed_ms <= 0:
            return
        value = float(elapsed_ms)
        with self._lock:
            workload_map = self._engines.setdefault(engine, {})
            key = self._key(engine, workload)
            sample = workload_map.get(key)
            if sample is None:
                workload_map[key] = _Sample(ewma=value)
            else:
                sample.ewma = self.alpha * value + (1.0 - self.alpha) * sample.ewma
                sample.count += 1

    def estimate(self, engine: str, workload: str = "sql", min_samples: int = 2) -> float | None:
        with self._lock:
            sample = self._engines.get(engine, {}).get(self._key(engine, workload))
            if sample is None or sample.count < min_samples:
                return None
            return float(sample.ewma)

    def stats(self, engine: str, workload: str = "sql") -> dict[str, Any]:
        with self._lock:
            sample = self._engines.get(engine, {}).get(self._key(engine, workload))
            if sample is None:
                return {"samples": 0, "ewma_ms": None}
            return {"samples": sample.count, "ewma_ms": round(sample.ewma, 1)}

    def reset(self, engine: str | None = None) -> None:
        with self._lock:
            if engine is None:
                self._engines.clear()
            else:
                self._engines.pop(engine, None)


LATENCY = LatencyRegistry()


class InflightRegistry:
    """Counts currently executing real reads per engine to price queue pressure."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: dict[str, int] = defaultdict(int)

    def begin(self, engine: str) -> None:
        with self._lock:
            self._counts[engine] = self._counts.get(engine, 0) + 1

    def end(self, engine: str) -> None:
        with self._lock:
            self._counts[engine] = max(0, self._counts.get(engine, 0) - 1)

    def count(self, engine: str) -> int:
        with self._lock:
            return int(self._counts.get(engine, 0))

    def reset(self, engine: str | None = None) -> None:
        with self._lock:
            if engine is None:
                self._counts.clear()
            else:
                self._counts.pop(engine, None)


INFLIGHT = InflightRegistry()


def record_latency(engine: str, elapsed_ms: float, workload: str = "sql") -> None:
    LATENCY.record(engine, elapsed_ms, workload)


def begin_inflight(engine: str) -> None:
    INFLIGHT.begin(engine)


def end_inflight(engine: str) -> None:
    INFLIGHT.end(engine)


def workload_class(features: dict[str, Any], custom_sql: bool = False) -> str:
    """Stable workload bucket used as the telemetry key for SQL engines."""
    rows = float(features.get("effective_rows") or 0.0)
    bucket = "xlarge"
    for limit, name in _WORKLOAD_BUCKETS:
        if rows < limit:
            bucket = name
            break
    is_custom = bool(custom_sql or features.get("custom_sql"))
    return f"{bucket}:join={int(bool(features.get('join')))}:custom={int(is_custom)}"


def telemetry_key(engine: str, features: dict[str, Any], access_path_id: str | None = None) -> str:
    """Key under which a read's observed latency is recorded for ``engine``."""
    if engine == "hbase":
        return f"hbase:{access_path_id}" if access_path_id else "hbase"
    name = features.get("workload_class") or workload_class(features, bool(features.get("custom_sql")))
    return f"sql:{name}"


def point_kind(spec: dict[str, Any]) -> str | None:
    """Compatibility helper: legacy kind of the declaratively matched path."""
    path = resolve_access_path(spec)
    return path.legacy_kind if path else None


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


def _join_factor(rows: float, policy: RoutePolicy) -> float:
    return min(1.0, max(policy.join_cost_min_fraction,
                        rows / max(1.0, float(policy.join_cost_full_rows))))


def _estimate(engine: str, features: dict[str, Any], policy: RoutePolicy, *,
              custom_sql: bool, path: HBaseAccessPath | None = None) -> dict[str, Any]:
    rows = float(features["effective_rows"])
    join = bool(features["join"])
    join_factor = _join_factor(rows, policy) if join else 0.0
    if engine == "hbase":
        if path is None:
            raise ValueError("HBase 候选缺少访问路径。")
        cost = policy.hbase_point_ms if path.cost_tier == "point" else policy.hbase_curve_ms
        return {"cost_ms": round(cost, 1), "components": {"base_ms": round(cost, 1)}}
    if engine == "hive":
        base = policy.hive_base_ms
        row_cost = rows * policy.hive_row_ms
        join_cost = policy.hive_join_ms * join_factor
        custom_cost = policy.hive_custom_sql_ms if custom_sql else 0.0
        total = base + row_cost + join_cost + custom_cost
        return {
            "cost_ms": round(total, 1),
            "components": {"base_ms": round(base, 1), "scan_ms": round(row_cost, 1),
                           "join_ms": round(join_cost, 1), "join_factor": round(join_factor, 3),
                           "custom_sql_ms": round(custom_cost, 1)},
        }
    base = policy.mysql_base_ms
    row_cost = rows * policy.mysql_row_ms
    join_cost = policy.mysql_join_ms * join_factor
    custom_cost = policy.mysql_custom_sql_ms if custom_sql else 0.0
    total = base + row_cost + join_cost + custom_cost
    return {
        "cost_ms": round(total, 1),
        "components": {"base_ms": round(base, 1), "scan_ms": round(row_cost, 1),
                       "join_ms": round(join_cost, 1), "join_factor": round(join_factor, 3),
                       "custom_sql_ms": round(custom_cost, 1)},
    }


def _blend_observed(engine: str, estimated: float, policy: RoutePolicy,
                    workload: str) -> tuple[float, float | None, int, str]:
    stats = LATENCY.stats(engine, workload)
    samples = int(stats.get("samples") or 0)
    observed = LATENCY.estimate(engine, workload, policy.telemetry_min_samples)
    if observed is None:
        return estimated, None, samples, "prior"
    blended = (1.0 - policy.telemetry_weight) * estimated + policy.telemetry_weight * observed
    return round(blended, 1), round(observed, 1), samples, "telemetry"


def _unwrap_ports(ports: Any) -> Any:
    seen: set[int] = set()
    while ports is not None and id(ports) not in seen:
        seen.add(id(ports))
        nxt = getattr(ports, "_ports", None) or getattr(ports, "real", None)
        if nxt is None:
            return ports
        ports = nxt
    return ports


def _hbase_connection_state(ports: Any, mock: bool) -> tuple[bool, str]:
    """Return (is_warm, state_label) without opening a connection or issuing a query."""
    backing = _unwrap_ports(ports)
    if mock or getattr(ports, "mode", None) == "mock" or getattr(backing, "mode", None) == "mock":
        return True, "mock"
    repo = getattr(backing, "_hbase_repo", None)
    if repo is None:
        return False, "cold"
    connected = getattr(repo, "connected", None)
    if connected is None:
        connected = getattr(repo, "_conn", None) is not None
    return (True, "warm") if connected else (False, "cold")


def _cold_start_cost(policy: RoutePolicy) -> tuple[float, str]:
    """Cold connection surcharge; calibrate separately from warm read telemetry."""
    observed = LATENCY.estimate("hbase", "hbase:connect", policy.telemetry_min_samples)
    if observed is None:
        return round(policy.hbase_cold_start_ms, 1), "prior"
    blended = (1.0 - policy.telemetry_weight) * policy.hbase_cold_start_ms + policy.telemetry_weight * observed
    return round(blended, 1), "telemetry"


def _pool_waiting(engine: str, cfg: dict) -> bool:
    if engine != "hive":
        return False
    ports = _unwrap_ports(cfg.get("ports"))
    pool = getattr(ports, "_hive_pool", None)
    if pool is None or int(getattr(pool, "max_size", 0) or 0) <= 0:
        return False
    lock, idle = getattr(pool, "_lock", None), getattr(pool, "_idle", None)
    if lock is None or idle is None:
        return False
    try:
        with lock:
            return len(idle) == 0
    except Exception:
        return False


def _pressure(engine: str, cfg: dict, policy: RoutePolicy) -> dict[str, Any]:
    inflight = INFLIGHT.count(engine)
    unit = {"mysql": policy.mysql_queue_ms, "hive": policy.hive_queue_ms,
            "hbase": policy.hbase_queue_ms}.get(engine, 0.0)
    pool_waiting = _pool_waiting(engine, cfg)
    pool_ms = policy.hive_pool_wait_ms if pool_waiting else 0.0
    pressure = round(inflight * unit + pool_ms, 1)
    return {"pressure_ms": pressure, "inflight": inflight, "pool_waiting": pool_waiting,
            "pool_wait_ms": round(pool_ms, 1), "queue_unit_ms": round(unit, 1)}


def _remaining_budget_ms(cfg: dict) -> float | None:
    deadline = cfg.get("deadline")
    if deadline is None:
        budget = cfg.get("budget")
        deadline = getattr(budget, "deadline", None)
    if not isinstance(deadline, (int, float)) or isinstance(deadline, bool):
        return None
    return round(max(0.0, (float(deadline) - time.monotonic()) * 1000.0), 1)


def _route_cache(cfg: dict) -> dict[str, Any] | None:
    budget = cfg.get("budget")
    if budget is not None:
        cache = getattr(budget, "routing_cache", None)
        if isinstance(cache, dict):
            return cache
        try:
            cache = {}
            setattr(budget, "routing_cache", cache)
            return cache
        except Exception:
            pass
    cache = cfg.get("routing_cache")
    if isinstance(cache, dict):
        return cache
    try:
        cache = {}
        cfg["routing_cache"] = cache
        return cache
    except Exception:
        return None


def describe_route(decision: dict[str, Any] | None) -> str:
    """Short human-readable audit line for a route decision."""
    if not isinstance(decision, dict) or not decision.get("chosen"):
        return ""
    mode = {"explicit": "显式来源", "preferred": "偏好来源", "cost": "代价选择"}.get(decision.get("mode"), "选源")
    reason = decision.get("reason") or ""
    return f"{mode} {decision['chosen']}" + (f"：{reason}" if reason else "")


_SQL_FALLBACK_KEYS = ("tool_name", "strategy", "goal", "expected_source", "params", "sql", "display_sql")


def _remember_sql_fallback(plan: dict) -> None:
    """Keep the compiled SQL plan so an optional HBase miss can re-route without recompiling."""
    if plan.get("tool_name") == SQL_TOOL_NAME and plan.get("sql"):
        plan["_sql_fallback"] = {key: copy.deepcopy(plan.get(key)) for key in _SQL_FALLBACK_KEYS}


def route(plan: dict, task: dict, cfg: dict, tools: dict) -> None:
    """Apply authority first, then capability, proof, health and pure cost."""
    budget = cfg.get("budget")
    access = getattr(budget, "policy", cfg.get("access"))
    constraint = SourceConstraint(required=task.get("required_source"), preferred=task.get("preferred_source"),
                                  exclude=task.get("exclude_sources") or [])
    allowed = constraint.allowed() & getattr(access, "sources", ALL_SOURCES)
    if plan["tool_name"] != SQL_TOOL_NAME:
        if plan["expected_source"] not in allowed:
            raise ValueError("当前来源限制不允许读取该业务窗口。")
        bound = plan["expected_source"]
        fixed_candidates = []
        for name in ("mysql", "hive", "hbase"):
            if name == bound:
                fixed_candidates.append({"engine": name, "eligible": True, "chosen": True,
                                         "score_ms": None, "cost_ms": None,
                                         "reason_code": "capability_bound", "reason": "该工具绑定此固定业务通道"})
            else:
                fixed_candidates.append({"engine": name, "eligible": False, "chosen": False,
                                         "score_ms": None, "cost_ms": None,
                                         "reason_code": "capability_fixed",
                                         "reason": f"业务工具固定读取 {bound}，不参与三源评分"})
        decision = {"mode": "explicit", "chosen": bound, "reason_code": "capability_bound",
                    "reason": "该工具绑定固定业务通道", "cost_ms": None, "score_ms": None,
                    "remaining_budget_ms": _remaining_budget_ms(cfg), "budget_exceeded": False,
                    "features": {}, "candidates": fixed_candidates}
        plan["route_decision"] = decision
        return

    semantic = plan["semantic_summary"]
    tables = list(dict.fromkeys(semantic["tables"]))
    if not set(tables) <= set(getattr(access, "tables", tables)) or not set(tables) <= set(cfg.get("allowed_tables", tables)):
        raise ValueError("该查询使用了未授权的业务表。")
    spec = semantic.get("query_spec") or {}
    reconcile = bool(cfg.get("reconcile_sources"))
    hbase_path = (resolve_access_path(spec)
                  if plan["strategy"] == "semantic" and not reconcile else None)
    explicit = constraint.required or task.get("source_hint")
    preferred = constraint.preferred
    history = plan["goal"] in ("history", "details")
    if explicit and explicit != "auto":
        plan["expected_source"] = explicit
    policy = _policy(cfg)
    ports = cfg.get("ports")
    mock = getattr(ports, "mode", None) == "mock"
    hbase_warm, hbase_state = ((True, "mock") if hbase_path is None
                               else _hbase_connection_state(ports, mock))
    manifest = None
    filters = {**plan["window"], **semantic.get("filters", {})}
    keys = {k: filters.get(k) for k in _SQL_COVERAGE_FIELDS}
    custom_sql = bool(plan.get("strategy") == "model_sql" or task.get("action") == "submit_read_query")
    features = _estimated_rows(filters, spec, plan.get("window") or {}, tables, str(plan.get("goal") or ""),
                               window_summary=bool(semantic.get("window_summary")))
    features["point_kind"] = hbase_path.legacy_kind if hbase_path else None
    features["access_path_id"] = hbase_path.id if hbase_path else None
    features["hbase_table"] = hbase_path.table if hbase_path else None
    features["scan_kind"] = hbase_path.scan_kind if hbase_path else None
    features["hbase_connection"] = hbase_state if hbase_path else None
    features["custom_sql"] = custom_sql
    features["workload_class"] = workload_class(features, custom_sql)
    features["window_summary"] = bool(semantic.get("window_summary"))
    remaining_ms = _remaining_budget_ms(cfg)

    # Freeze one decision per logical query inside the same turn/budget so
    # multi-stat reads that share one compiled SQL cannot switch engines after
    # telemetry updates between sibling calls.
    cache_key = hashlib.sha1(json.dumps({
        "tool": plan["tool_name"], "strategy": plan["strategy"], "sql": plan.get("sql") or "",
        "tables": tables, "filters": filters, "window": plan.get("window") or {},
        "scope": plan.get("scope") or {}, "window_summary": features["window_summary"],
        "goal": "" if plan.get("sql") else plan.get("goal"), "custom_sql": custom_sql,
        "access_path_id": hbase_path.id if hbase_path else None,
        "hbase_connection": features["hbase_connection"],
        "required": task.get("required_source"), "preferred": task.get("preferred_source"),
        "source_hint": task.get("source_hint"), "exclude": sorted(task.get("exclude_sources") or []),
        "allowed": sorted(allowed),
    }, sort_keys=True, default=str, ensure_ascii=False).encode("utf-8")).hexdigest()
    cache = _route_cache(cfg)
    cached = cache.get(cache_key) if isinstance(cache, dict) else None
    if isinstance(cached, dict) and cached.get("chosen"):
        decision = copy.deepcopy(cached["decision"])
        decision["cached"] = True
        decision["remaining_budget_ms"] = remaining_ms
        if remaining_ms is not None:
            decision["budget_exceeded"] = bool(
                isinstance(decision.get("score_ms"), (int, float))
                and decision["score_ms"] > remaining_ms
            )
        plan["route_decision"] = decision
        if cached.get("note"):
            plan["source_note"] = cached["note"]
        chosen = cached["chosen"]
        if chosen == "hbase":
            path = access_path_by_id(cached.get("path_id"))
            if path is None:
                raise LookupError("缓存的 HBase 访问路径已不可用。")
            _remember_sql_fallback(plan)
            compile_hbase_plan(plan, path, spec)
        else:
            plan["params"]["engine"] = plan["expected_source"] = chosen
        return

    # Always list all three engines so the UI can explain why each one competed or
    # was excluded. Only hard-constraint-eligible engines enter the selection map.
    engine_names = ["mysql", "hive", "hbase"]
    hard_explicit = bool(explicit and explicit != "auto")

    candidates: list[dict[str, Any]] = []
    eligible: dict[str, dict[str, Any]] = {}
    omitted = ""
    for engine in engine_names:
        if engine not in allowed or engine not in ("mysql", "hive", "hbase"):
            candidates.append({"engine": engine, "eligible": False, "reason_code": "not_allowed",
                               "reason": "当前任务授权或排除规则不允许读取该来源"})
            continue
        if hard_explicit and engine != explicit:
            candidates.append({"engine": engine, "eligible": False, "reason_code": "not_allowed",
                               "reason": f"任务显式指定仅使用 {explicit}，该来源未参与选源竞争"})
            continue
        if engine == "hbase" and hbase_path is None:
            candidates.append({"engine": engine, "eligible": False, "reason_code": "shape_unsupported",
                               "reason": "当前指标、范围或统计粒度无匹配的 HBase 行键访问路径"})
            if explicit == "hbase":
                raise ValueError("HBase 不支持该范围、指标或统计粒度。")
            continue
        proof_tables = list(semantic.get("proof_tables") or tables)
        is_optional = engine != explicit and engine != "mysql"
        if not mock:
            manifest = manifest or getattr(budget, "coverage", None) or snapshot()
            if engine == "hbase":
                datasets = [hbase_path.table]
                coverage_keys = {name: filters.get(name) for name in hbase_path.coverage_fields}
            else:
                datasets = proof_tables
                coverage_keys = keys
            states = {manifest.status(engine, name, **coverage_keys) for name in datasets}
            if "uncovered" in states or (is_optional and states != {"verified"}):
                reason = "coverage_uncovered" if "uncovered" in states else "coverage_unverified"
                omitted = ("{} 的装载或覆盖校验未通过。".format(engine) if "uncovered" in states else
                           "{} 缺少该范围的覆盖证明。".format(engine))
                record = {"engine": engine, "eligible": False, "reason_code": reason,
                          "reason": omitted}
                if engine == "hbase" and hbase_path is not None:
                    record.update(access_path_id=hbase_path.id, table=hbase_path.table,
                                  scan_kind=hbase_path.scan_kind, connection_state=hbase_state)
                candidates.append(record)
                continue
        path = hbase_path if engine == "hbase" else None
        cost_info = _estimate(engine, features, policy, custom_sql=custom_sql, path=path)
        cold_start_ms = 0.0
        cold_start_source = None
        if path is not None:
            if not hbase_warm:
                cold_start_ms, cold_start_source = _cold_start_cost(policy)
            cost_info["cost_ms"] = round(cost_info["cost_ms"] + cold_start_ms, 1)
            cost_info["components"]["cold_start_ms"] = round(cold_start_ms, 1)
        tkey = telemetry_key(engine, features, path.id if path else None)
        cost_ms, observed, samples, cost_source = _blend_observed(engine, cost_info["cost_ms"], policy, tkey)
        pressure = _pressure(engine, cfg, policy)
        score_ms = round(cost_ms + pressure["pressure_ms"], 1)
        budget_fit = remaining_ms is None or score_ms <= remaining_ms
        record = {
            "engine": engine,
            "eligible": True,
            "cost_ms": cost_ms,
            "components": cost_info["components"],
            "cost_source": cost_source,
            "observed_ms": observed,
            "observed_samples": samples,
            "telemetry_key": tkey,
            "pressure_ms": pressure["pressure_ms"],
            "inflight": pressure["inflight"],
            "pool_waiting": pressure["pool_waiting"],
            "pool_wait_ms": pressure["pool_wait_ms"],
            "score_ms": score_ms,
            "budget_fit": budget_fit,
            "reason_code": "eligible",
        }
        if path is not None:
            record.update(lookup=path.legacy_kind, access_path_id=path.id,
                          table=path.table, scan_kind=path.scan_kind,
                          connection_state=hbase_state, cold_start_ms=cold_start_ms,
                          cold_start_source=cold_start_source)
        candidates.append(record)
        eligible[engine] = record

    if not eligible:
        if omitted:
            raise LookupError(omitted)
        raise ValueError("没有符合指定来源和权限的可用查询。")

    # Choose: explicit > preferred > budget-aware lowest score.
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
        fit_available = any(item.get("budget_fit") for item in eligible.values())
        if fit_available:
            for engine_name, item in list(eligible.items()):
                if not item.get("budget_fit"):
                    item.update(eligible=False, reason_code="over_budget",
                                reason="预计超出当前回合剩余预算")
                    del eligible[engine_name]
        ranking = sorted(
            eligible.values(),
            key=lambda item: (
                item["score_ms"],
                policy.preferred_tie_break.index(item["engine"])
                if item["engine"] in policy.preferred_tie_break else 99,
            ),
        )
        for index, candidate in enumerate(ranking):
            engine = candidate["engine"]
            is_optional = engine != explicit and engine != "mysql"
            if is_optional:
                tool = tools.get("hbase_lookup" if engine == "hbase" else SQL_TOOL_NAME)
                if tool is None or tool.source_status(engine) not in ("ready", "mock"):
                    omitted = f"{engine} 当前不可用。"
                    candidate.update(eligible=False, reason_code="source_unavailable", reason=omitted)
                    continue
            chosen = engine
            all_over_budget = remaining_ms is not None and not candidate.get("budget_fit", True)
            reason_code = ("lowest_cost_over_budget" if all_over_budget and mode == "cost"
                           else "lowest_cost" if mode == "cost" else "preferred_fallback")
            if mode == "cost":
                rival = next((item for item in ranking[index + 1:] if item["engine"] != engine), None)
                delta = (f"，较 {rival['engine']} 评分 {rival['score_ms']:g} ms" if rival else "")
                extra = []
                if candidate.get("cold_start_ms"):
                    extra.append(f"冷启动 +{candidate['cold_start_ms']:g} ms")
                if candidate.get("pressure_ms"):
                    extra.append(f"并发压力 +{candidate['pressure_ms']:g} ms")
                if candidate.get("observed_ms") is not None:
                    extra.append(f"实测 EWMA {candidate['observed_ms']:g} ms")
                suffix = ("（" + "，".join(extra) + "）") if extra else ""
                reason = f"预计评分 {candidate['score_ms']:g} ms 为最低{delta}{suffix}"
            else:
                reason = "偏好来源不可用，按代价选择可用来源"
            break
        if chosen is None:
            raise LookupError(omitted or "没有符合条件的可用查询。")

    for candidate in candidates:
        candidate["chosen"] = candidate.get("engine") == chosen
    winner = eligible.get(chosen) or next((c for c in candidates if c.get("engine") == chosen), {})
    budget_exceeded = remaining_ms is not None and not winner.get("budget_fit", True)
    decision = {
        "mode": mode,
        "chosen": chosen,
        "reason_code": reason_code,
        "reason": reason,
        "cost_ms": winner.get("cost_ms"),
        "score_ms": winner.get("score_ms"),
        "cost_source": winner.get("cost_source"),
        "pressure_ms": winner.get("pressure_ms"),
        "remaining_budget_ms": remaining_ms,
        "budget_exceeded": budget_exceeded,
        "access_path_id": winner.get("access_path_id") if chosen == "hbase" else None,
        "resolved_access_path_id": hbase_path.id if hbase_path else None,
        "hbase_table": winner.get("table") if chosen == "hbase" else None,
        "scan_kind": winner.get("scan_kind") if chosen == "hbase" else None,
        "hbase_connection": features.get("hbase_connection"),
        "hbase_cold_start_ms": next(
            (c.get("cold_start_ms") for c in candidates
             if c.get("engine") == "hbase" and c.get("eligible")), None),
        "features": features,
        "candidates": candidates,
    }
    plan["route_decision"] = decision
    if omitted and (preferred or history or (explicit and explicit != "auto" and explicit != chosen)):
        plan["source_note"] = f"{omitted}本次使用 {chosen}。"

    if chosen == "hbase":
        if hbase_path is None:
            raise LookupError("HBase 访问路径不可用。")
        _remember_sql_fallback(plan)
        compile_hbase_plan(plan, hbase_path, spec)
    else:
        plan["params"]["engine"] = plan["expected_source"] = chosen
    if isinstance(cache, dict):
        cache[cache_key] = {"decision": copy.deepcopy(decision), "chosen": chosen,
                            "path_id": hbase_path.id if chosen == "hbase" and hbase_path else None,
                            "note": plan.get("source_note")}


__all__ = [
    "DEFAULT_POLICY", "INFLIGHT", "LATENCY", "InflightRegistry", "LatencyRegistry", "RoutePolicy",
    "begin_inflight", "describe_route", "end_inflight", "point_kind", "record_latency", "route",
    "telemetry_key", "workload_class",
]
