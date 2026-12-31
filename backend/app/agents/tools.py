"""Four registered data tools for the query agent.

Registered exclusively on the backend per 开发与协作指南.md §10.6:
1. `sql_query`      - Read-only SQL over 18 whitelisted tables (`cpw_ro`/Hive, LIMIT 500; MySQL 10s / Hive configured timeout)
2. `hbase_lookup`    - Street 96-slot prefix scan / grid snapshot lookup (MySQL fallback)
3. `realtime_stats`  - Current realtime window & alerts via Role B service/API
4. `forecast_lookup` - Forecast series, metrics & 4-slot warnings via Role C forecast service
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import socket
import time
from abc import ABC, abstractmethod
from collections.abc import Coroutine, Mapping, Sequence
from datetime import datetime
from typing import Any, Literal, TypeVar, get_args
from weakref import WeakKeyDictionary

import sqlglot
from sqlglot import exp

from app.agents.chart import sanitize_rows, sanitize_value
from app.agents.guard import validate_sql_ast
from app.agents.lexicon import hour_to_slot
from app.agents.runtime.execution import sql_timeout
from app.data_sources.hbase_repo import normalize_grid_observation
from app.agents.settings import get_agent_settings
from app.data_sources.mysql_repo import (
    FORECAST_MISSING_TABLE_NOTE,
    FORECAST_MISSING_TABLE_SOURCE,
    is_mysql_missing_table_error,
)
from app.data_sources.ports import DataSourcePorts, ForecastReadKind, RealtimeReadKind
from app.services.forecast import WarningThreshold, compute_metrics, evaluate_grid_warning

ToolSourceStatus = Literal["ready", "unavailable", "placeholder", "mock"]
_T = TypeVar("_T")
_TCP_NEG_CACHE: WeakKeyDictionary[Any, dict[tuple[str, int], float]] = WeakKeyDictionary()
_TCP_NEG_TTL_SEC = 10.0


def _unwrap_ports(ports: DataSourcePorts | None) -> DataSourcePorts | None:
    """Peel AuthorizedPorts / DevelopmentPorts wrappers to reach the concrete backing port."""
    seen: set[int] = set()
    cur = ports
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        nxt = getattr(cur, "_ports", None)
        if nxt is not None:
            cur = nxt
            continue
        nxt = getattr(cur, "real", None)
        if nxt is not None:
            cur = nxt
            continue
        break
    return cur


def _probe_tcp_cached(ports: Any, host: str, port: int, timeout: float = 0.25) -> bool:
    endpoint = (host, int(port))
    now = time.monotonic()
    neg = None
    if ports is not None:
        try:
            neg = _TCP_NEG_CACHE.get(ports)
        except TypeError:
            neg = None
    if neg is not None:
        expires = neg.get(endpoint, 0.0)
        if expires > now:
            return False
    try:
        with socket.create_connection(endpoint, timeout=timeout):
            if neg is not None:
                neg.pop(endpoint, None)
            return True
    except OSError:
        if ports is not None:
            try:
                _TCP_NEG_CACHE.setdefault(ports, {})[endpoint] = now + _TCP_NEG_TTL_SEC
            except TypeError:
                pass
        return False


def _run_sync(coro: Coroutine[Any, Any, _T]) -> _T:
    """Execute an async coroutine cleanly whether or not an event loop is already running."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _probe_mysql_tcp(ports: DataSourcePorts | None) -> bool:
    """Best-effort non-throwing check for MySQL configuration & TCP reachability."""
    try:
        from app.agents.hive.mysql_ro import AgentPorts

        settings = ports.settings if isinstance(ports, AgentPorts) else get_agent_settings()
        pw = (settings.mysql_ro_password or "").strip()
        if not pw or pw.upper() == "CHANGE_ME":
            return False
        timeout = min(0.25, float(settings.mysql_connect_timeout_sec or 1))
        with socket.create_connection((settings.mysql_host, int(settings.mysql_port)), timeout=timeout):
            return True
    except Exception:
        return False


def _extract_tables_from_sql(sql: str) -> list[str]:
    try:
        tree = sqlglot.parse_one(sql, read="mysql")
    except Exception:
        return []
    cte_names = {
        (cte.alias_or_name or "").lower()
        for cte in tree.find_all(exp.CTE)
        if cte.alias_or_name
    }
    tables: list[str] = []
    for tbl in tree.find_all(exp.Table):
        name = (tbl.name or "").lower()
        if not name or (not tbl.db and name in cte_names):
            continue
        if name not in tables:
            tables.append(name)
    return tables


def _derive_date_slot_from_window(window_start: Any) -> tuple[str | None, int | None]:
    if not window_start:
        return None, None
    try:
        raw = str(window_start).strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(raw)
        return dt.date().isoformat(), hour_to_slot(dt.hour, dt.minute)
    except Exception:
        return None, None


SQL_TOOL_NAME = "sql_query"
LEGACY_SQL_TOOL_NAME = "hive_query"
SQL_TOOL_NAMES = (SQL_TOOL_NAME, LEGACY_SQL_TOOL_NAME)


def canonical_tool_name(tool_name: str | None) -> str:
    """Return the current name for legacy SQL tool references."""
    name = str(tool_name or "")
    return SQL_TOOL_NAME if name == LEGACY_SQL_TOOL_NAME else name


def is_sql_tool(tool_name: str | None) -> bool:
    return str(tool_name or "") in SQL_TOOL_NAMES


def resolve_sql_tool(tools: Mapping[str, "BaseAgentTool"] | None) -> "BaseAgentTool | None":
    """Resolve the controlled SQL tool from a new or legacy (hive_query) registry."""
    if not tools:
        return None
    return tools.get(SQL_TOOL_NAME) or tools.get(LEGACY_SQL_TOOL_NAME)


class BaseAgentTool(ABC):
    """Unified minimal contract required by 开发与协作指南.md §3."""

    tool_name: str
    input_schema: dict[str, Any]

    def __init__(self, ports: DataSourcePorts | None = None) -> None:
        self._ports = ports

    def _get_ports(self) -> DataSourcePorts:
        if self._ports is None:
            from app.agents.hive.mysql_ro import AgentPorts

            self._ports = AgentPorts()
        return self._ports

    def _engine(self, params: dict[str, Any]) -> str:
        return {"hbase_lookup": "hbase", "realtime_stats": "realtime",
                "forecast_lookup": "forecast"}.get(self.tool_name, params.get("engine") or "mysql")

    def source_status(self, engine: str | None = None) -> ToolSourceStatus:
        """Connectivity hint only. The result and trace identify the actual source."""
        from app.agents.hive.mysql_ro import AgentPorts

        key = self._engine({"engine": engine})
        ports = self._ports
        if getattr(ports, "mode", "") == "mock" or key in getattr(ports, "sources", ()):
            return "mock"
        backing = _unwrap_ports(ports)
        if getattr(backing, "mode", "") == "mock" or key in getattr(backing, "sources", ()):
            return "mock"
        if backing is not None and not isinstance(backing, AgentPorts):
            return "ready"  # An injected provider may be in process, with no TCP service.
        settings = backing.settings if backing else get_agent_settings()
        if key not in ("hive", "hbase"):
            return "ready" if _probe_mysql_tcp(backing) else "unavailable"
        if not (settings.hive_enabled if key == "hive" else settings.hbase_enabled):
            return "unavailable"
        endpoint = ((settings.hive_host, settings.hive_port) if key == "hive" else
                    (settings.hbase_thrift_host, settings.hbase_thrift_port))
        return "ready" if _probe_tcp_cached(backing, endpoint[0], endpoint[1], timeout=0.25) else "unavailable"

    async def aexecute(self, params: dict[str, Any]) -> dict[str, Any]:
        """Keep the source label accurate even when the port fails before returning rows."""
        result = await self._read(params)
        engine = self._engine(params)
        if is_sql_tool(self.tool_name):
            # Engine is an execution fact, never inferred from the shared tool name.
            result["engine"] = str(result.get("engine") or engine)
        elif self.tool_name == "hbase_lookup":
            result["engine"] = str(result.get("engine") or ("mysql" if result.get("fallback_used") else "hbase"))
        if (getattr(self._ports, "mode", "") == "mock" or
                engine in getattr(self._ports, "sources", ())):
            result["mode"] = "mock"
            if result.get("status") not in ("ok", "empty"):
                result["source"] = f"mock.{engine}"
        return result

    @abstractmethod
    async def _read(self, params: dict[str, Any]) -> dict[str, Any]:
        """Read an approved source and normalize its response."""

    def execute(self, params: dict[str, Any]) -> dict[str, Any]:
        """Run the restricted tool query synchronously (works both inside and outside an event loop)."""
        return _run_sync(self.aexecute(params))


class SqlQueryTool(BaseAgentTool):
    tool_name = SQL_TOOL_NAME
    input_schema = {
        "type": "object",
        "properties": {
            "sql": {"type": "string"},
            "params": {"type": ["array", "object"]},
            "engine": {"type": "string", "enum": ["mysql", "hive"]},
            "timeout_s": {"type": "number", "exclusiveMinimum": 0, "maximum": 60},
            "method": {"type": "string", "enum": ["template", "semantic", "model_sql"]},
            "limit": {"type": "integer", "minimum": 1, "maximum": 500},
        },
        "required": ["sql"],
    }

    def _settings(self) -> Any:
        ports = self._ports
        budget_settings = getattr(getattr(ports, "_budget", None), "settings", None)
        if budget_settings is not None:
            return budget_settings
        direct = getattr(ports, "settings", None)
        if direct is not None:
            return direct
        backing = _unwrap_ports(ports)
        if backing is not None and getattr(backing, "settings", None) is not None:
            return backing.settings
        return get_agent_settings()

    async def _read(self, params: dict[str, Any]) -> dict[str, Any]:
        started = time.perf_counter()
        raw_sql = str(params.get("sql") or "").strip()
        engine = str(params.get("engine") or "mysql").strip().lower()
        settings = self._settings()
        default_timeout = (
            float(getattr(settings, "hive_query_timeout_sec", 10) or 10) if engine == "hive" else 10.0
        )
        requested_timeout = params.get("timeout_s")
        timeout_s = sql_timeout(engine, settings, default_timeout if requested_timeout is None else requested_timeout)
        limit = max(1, min(500, int(params.get("limit") or 500)))
        raw_params = params.get("params")

        def elapsed_ms() -> float:
            return round((time.perf_counter() - started) * 1000.0, 2)

        def failure(status: str, error: str, *, error_kind: str, source: str = SQL_TOOL_NAME,
                    sql: str = raw_sql, tables: list[str] | None = None) -> dict[str, Any]:
            return {
                "rows": [],
                "row_count": 0,
                "source": source,
                "mode": "real",
                "data_time": None,
                "elapsed_ms": elapsed_ms(),
                "sql": sql,
                "tables": tables or [],
                "status": status,
                "error": error,
                "error_kind": error_kind,
            }

        def hive_failure(kind: str, detail: str, *, sql: str, tables: list[str], source: str) -> str:
            host = getattr(settings, "hive_host", "127.0.0.1")
            port = getattr(settings, "hive_port", 10000)
            lowered = detail.lower()
            if kind == "timeout":
                return f"Hive 查询超时（预算 {timeout_s:g} 秒），已取消未完成查询；请缩小范围或稍后重试。"
            if "未配置" in detail or "未启用" in detail or "hive_enabled" in lowered:
                return "Hive 数据源未启用或未配置，无法执行指定来源查询。"
            if any(token in lowered for token in ("timed out", "timeout", "超时")):
                return f"HiveServer2 连接超时（{host}:{port}）：请确认 Hive 服务已启动且端口可达；本轮未改用 MySQL。"
            return f"HiveServer2 不可达（{host}:{port}）：请确认 Hive 服务已启动且端口可达；本轮未改用 MySQL。"

        if engine not in ("mysql", "hive"):
            return failure("invalid_params", f"不支持的查询引擎: {engine!r}", error_kind="invalid_params")

        if raw_params is None:
            bound_params: Mapping[str, Any] | Sequence[Any] = ()
        elif isinstance(raw_params, (Mapping, list, tuple)):
            bound_params = raw_params
        else:
            return failure("invalid_params", "params 必须为数组或对象", error_kind="invalid_params")

        # Mandatory AST guardrail validation BEFORE calling DataSourcePorts
        guard = validate_sql_ast(raw_sql, max_limit=limit)
        if not guard.allowed or not guard.rewritten_sql:
            return failure("rejected", guard.reason or "SQL 未通过 AST 只读安全护栏校验",
                           error_kind="rejected", source="guard")

        rewritten_sql = guard.rewritten_sql
        tables = _extract_tables_from_sql(rewritten_sql)
        default_source = ", ".join(f"cpw_app.{t}" for t in tables) if tables else "cpw_app"
        if engine == "hive":
            default_source = "HiveServer2 " + default_source
        ports = self._get_ports()
        from app.agents.hive.mysql_ro import (
            DataSourceTimeoutError,
            DataSourceUnavailableError,
            SqlExecutionError,
        )

        try:
            res = await asyncio.wait_for(ports.select(
                engine,  # type: ignore[arg-type]
                rewritten_sql,
                bound_params,  # type: ignore[arg-type]
                timeout_s=timeout_s,
                limit=limit,
            ), timeout=timeout_s)
        except (TimeoutError, DataSourceTimeoutError) as exc:
            error = (
                hive_failure("timeout", str(exc), sql=rewritten_sql, tables=tables, source=default_source)
                if engine == "hive" else "查询超时，请缩小范围"
            )
            return failure("timeout", error, error_kind="timeout", source=default_source,
                           sql=rewritten_sql, tables=tables)
        except SqlExecutionError as exc:
            return failure("query_error", str(exc), error_kind="query_error", source=default_source,
                           sql=rewritten_sql, tables=tables)
        except DataSourceUnavailableError as exc:
            error = (
                hive_failure("unavailable", str(exc), sql=rewritten_sql, tables=tables, source=default_source)
                if engine == "hive" else str(exc)
            )
            return failure("unavailable", error, error_kind="unavailable", source=default_source,
                           sql=rewritten_sql, tables=tables)
        except PermissionError as exc:
            return failure("rejected", str(exc), error_kind="permission", source="guard",
                           sql=rewritten_sql, tables=tables)

        rows = sanitize_rows(list(res.get("rows") or []))
        if engine == "hive" and not (res.get("mode") == "mock" or res.get("engine") == "hive"
                                     or str(res.get("source", "")).lower().startswith("hive")):
            return failure("unavailable", "无法核实 Hive 实际读取来源", error_kind="source_mismatch",
                           source=str(res.get("source") or "未知"), sql=str(res.get("sql") or rewritten_sql),
                           tables=tables)
        return {
            "read_id": res.get("read_id"),
            "rows": rows[:limit],
            "row_count": min(len(rows), limit),
            "truncated": bool(res.get("truncated") or len(rows) >= limit),
            "engine": engine,
            "source": str(res.get("source") or default_source),
            "verified_same_keys": res.get("mode") == "mock" and res.get("verified_same_keys") is True,
            "mode": str(res.get("mode") or "real"),
            "data_time": res.get("data_time"),
            "elapsed_ms": float(sanitize_value(res.get("elapsed_ms")) or 0.0),
            "sql": res.get("sql") or rewritten_sql,
            "tables": tables,
            "status": "ok" if rows else "empty",
        }


async def _point_lookup_mysql(ports: DataSourcePorts, kind: str, params: dict) -> dict:
    """Read the exact same key through the caller's authorized SQL port when HBase is disabled."""
    if kind == "grid_latest":
        sql = (
            "SELECT h.date, h.grid_id, d.district, d.street, d.lng, d.lat, "
            "h.energy_kwh, h.avg_charge_load_kw, h.load_ratio, h.avg_veh_count, "
            "h.avg_charging_veh_count, h.pile_count, h.capacity_kw, h.valid_slots "
            "FROM ads_grid_heatmap AS h "
            "JOIN dim_grid AS d ON h.grid_id = d.grid_id "
            "WHERE h.grid_id = :p1 "
            "ORDER BY h.date DESC LIMIT 1"
        )
        bindings, limit = {"p1": params["grid_id"]}, 1
    elif kind == "grid_15min":
        slot_sql = " AND p.slot = :p3" if params.get("slot") is not None else ""
        sql = (
            "SELECT p.date, p.slot, p.grid_id, d.district, d.street, p.charge_load_kw, "
            "p.station_load_kw, p.pv_gen_kw, p.charge_load_kw * 0.25 AS energy_kwh, "
            "p.veh_count, p.charging_veh_count, p.pile_occupied, p.capacity_kw, "
            "CASE WHEN p.capacity_kw > 0 THEN p.charge_load_kw / p.capacity_kw END AS load_ratio, "
            "p.missing_power, p.missing_vehicle, p.missing_pile "
            "FROM dws_panel AS p JOIN dim_grid AS d ON p.grid_id = d.grid_id "
            "WHERE p.grid_id = :p1 AND p.date = :p2" + slot_sql + " ORDER BY p.slot ASC LIMIT 96"
        )
        bindings = {"p1": params["grid_id"], "p2": params["date"]}
        if params.get("slot") is not None:
            bindings["p3"] = int(params["slot"])
        limit = 96
    else:
        bindings = {"p1": params["district"], "p2": params["street"], "p3": params["date"]}
        if kind == "street_daily":
            sql = (
                "SELECT date, district, street, energy_kwh, pile_count, capacity_kw, load_ratio "
                "FROM ads_street_daily "
                "WHERE district = :p1 AND street = :p2 AND date = :p3 "
                "LIMIT 1"
            )
            limit = 1
        else:
            sql = (
                "SELECT p.date, p.slot, "
                "SUM(p.charge_load_kw) AS charge_load_kw, "
                "SUM(p.station_load_kw) AS station_load_kw, "
                "SUM(p.pv_gen_kw) AS pv_gen_kw, "
                "SUM(p.veh_count) AS veh_count, "
                "SUM(p.charging_veh_count) AS charging_veh_count, "
                "SUM(p.capacity_kw) AS capacity_kw, "
                "SUM(p.charge_load_kw) / NULLIF(SUM(p.capacity_kw), 0) AS load_ratio, "
                "COUNT(DISTINCT p.grid_id) AS grid_count "
                "FROM dws_panel AS p "
                "JOIN dim_grid AS d ON p.grid_id = d.grid_id "
                "WHERE d.district = :p1 AND d.street = :p2 AND p.date = :p3 "
                "GROUP BY p.date, p.slot "
                "ORDER BY p.slot ASC LIMIT 96"
            )
            limit = 96
    guard = validate_sql_ast(sql, max_limit=limit)
    if not guard.allowed or not guard.rewritten_sql:
        raise PermissionError("回退查询未通过只读校验。")
    result = await ports.select("mysql", guard.rewritten_sql, bindings, limit=limit)
    return {**result, "source": f"HBase 未启用，回退 MySQL ({result.get('source') or 'cpw_app'})",
            "sql": guard.rewritten_sql, "params": bindings, "engine": "mysql"}


class HBaseLookupTool(BaseAgentTool):
    tool_name = "hbase_lookup"
    input_schema = {
        "type": "object",
        "properties": {
            "lookup_type": {
                "type": "string",
                "enum": ["street_15min", "street_daily", "grid_latest", "grid_15min"],
            },
            "require_hbase": {"type": "boolean"},
            "district": {"type": "string"},
            "street": {"type": "string"},
            "grid_id": {"type": "string"},
            "date": {"type": "string"},
            "slot": {"type": "integer", "minimum": 1, "maximum": 96},
        },
        "required": ["lookup_type"],
    }

    async def _read(self, params: dict[str, Any]) -> dict[str, Any]:
        lookup_type = str(params.get("lookup_type") or "").strip()
        district = str(params.get("district") or "").strip() or None
        street = str(params.get("street") or "").strip() or None
        grid_id = str(params.get("grid_id") or "").strip() or None
        date = str(params.get("date") or "").strip() or None
        slot = params.get("slot")
        if slot is not None:
            if isinstance(slot, bool) or not isinstance(slot, int) or not 1 <= slot <= 96:
                return {
                    "rows": [], "row_count": 0, "lookup_type": lookup_type,
                    "district": district, "street": street, "grid_id": grid_id, "date": date, "slot": slot,
                    "source": "hbase_lookup", "fallback_used": False, "mode": "real",
                    "data_time": None, "elapsed_ms": 0.0, "status": "invalid_params",
                    "error": "slot 必须是 1..96 的整数",
                }

        if lookup_type not in ("street_15min", "street_daily", "grid_latest", "grid_15min"):
            return {
                "rows": [],
                "row_count": 0,
                "lookup_type": lookup_type,
                "district": district,
                "street": street,
                "grid_id": grid_id,
                "date": date,
                "source": "hbase_lookup",
                "fallback_used": False,
                "mode": "real",
                "data_time": None,
                "elapsed_ms": 0.0,
                "status": "invalid_params",
                "error": f"不支持的 lookup_type: {lookup_type!r}",
            }

        missing_fields: list[str] = []
        if lookup_type == "grid_latest":
            if not grid_id:
                missing_fields.append("grid_id")
        elif lookup_type == "grid_15min":
            if not grid_id:
                missing_fields.append("grid_id")
            if not date:
                missing_fields.append("date")
        else:
            if not district:
                missing_fields.append("district")
            if not street:
                missing_fields.append("street")
            if not date:
                missing_fields.append("date")

        if missing_fields:
            return {
                "rows": [],
                "row_count": 0,
                "lookup_type": lookup_type,
                "district": district,
                "street": street,
                "grid_id": grid_id,
                "date": date,
                "source": "hbase_lookup",
                "fallback_used": False,
                "mode": "real",
                "data_time": None,
                "elapsed_ms": 0.0,
                "status": "missing_scope",
                "missing_fields": missing_fields,
                "error": f"点查缺少必要范围参数：{', '.join(missing_fields)}",
            }

        ports = self._get_ports()
        from app.agents.hive.mysql_ro import (
            DataSourceTimeoutError,
            DataSourceUnavailableError,
            HBaseDisabled,
            HBaseUnreachableError,
        )

        try:
            try:
                if lookup_type == "grid_latest":
                    res = await ports.grid_get(grid_id or "")
                elif lookup_type == "grid_15min":
                    res = await ports.grid_scan(grid_id or "", date or "", slot=slot)
                else:
                    res = await ports.street_scan(
                        district or "", street or "", date or "", daily=lookup_type == "street_daily",
                    )
            except (HBaseDisabled, HBaseUnreachableError):
                if params.get("require_hbase"):
                    raise
                res = await _point_lookup_mysql(ports, lookup_type, params)
        except DataSourceTimeoutError as exc:
            return {
                "rows": [],
                "row_count": 0,
                "lookup_type": lookup_type,
                "district": district,
                "street": street,
                "grid_id": grid_id,
                "date": date,
                "source": "hbase_lookup",
                "fallback_used": False,
                "mode": "real",
                "data_time": None,
                "elapsed_ms": 0.0,
                "status": "timeout",
                "error": str(exc),
            }
        except DataSourceUnavailableError as exc:
            return {
                "rows": [],
                "row_count": 0,
                "lookup_type": lookup_type,
                "district": district,
                "street": street,
                "grid_id": grid_id,
                "date": date,
                "source": "hbase_lookup",
                "fallback_used": False,
                "mode": "real",
                "data_time": None,
                "elapsed_ms": 0.0,
                "status": "unavailable",
                "error": str(exc),
            }

        rows = sanitize_rows(list(res.get("rows") or []))
        source = str(res.get("source") or "hbase_lookup")
        if lookup_type == "grid_15min":
            rows = [normalize_grid_observation(row) for row in rows]
        fallback_used = ("回退" in source) or ("mysql" in source.lower()) or ("fallback" in source.lower())
        if params.get("require_hbase") and (fallback_used or ("hbase" not in source.lower() and res.get("mode") != "mock")):
            return {"rows": [], "status": "unavailable", "source": source, "error": "未取得指定 HBase 数据"}
        return {
            "rows": rows,
            "truncated": bool(res.get("truncated")),
            "row_count": len(rows),
            "lookup_type": lookup_type,
            "district": district,
            "street": street,
            "grid_id": grid_id,
            "date": date,
            "slot": slot,
            "source": source,
            "fallback_used": fallback_used,
            "sql": res.get("sql"),
            "params": res.get("params"),
            "engine": res.get("engine"),
            "mode": str(res.get("mode") or "real"),
            "data_time": res.get("data_time") or date,
            "elapsed_ms": float(sanitize_value(res.get("elapsed_ms")) or 0.0),
            "status": "ok" if rows else "empty",
        }


class RealtimeStatsTool(BaseAgentTool):
    tool_name = "realtime_stats"
    input_schema = {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "enum": list(get_args(RealtimeReadKind)),
            },
            "district": {"type": "string"},
            "street": {"type": "string"},
            "grid_id": {"type": "string"},
            "date": {"type": "string"},
            "slot": {"type": "integer", "minimum": 1, "maximum": 96},
            "state": {"type": "string", "enum": ["open", "acknowledged", "all"]},
            "limit": {"type": "integer", "minimum": 1, "maximum": 500},
        },
        "required": ["query"],
    }

    async def _read(self, params: dict[str, Any]) -> dict[str, Any]:
        query = str(params.get("query") or "overview").strip()
        if query not in get_args(RealtimeReadKind):
            return {
                "rows": [],
                "row_count": 0,
                "window_start": None,
                "window_end": None,
                "date": None,
                "slot": None,
                "updated_at": None,
                "stale": True,
                "connected": False,
                "source": "cpw_app.rt_grid_15min",
                "mode": "real",
                "data_time": None,
                "elapsed_ms": 0.0,
                "status": "invalid_params",
                "error": f"不支持的实时查询类型: {query!r}",
            }

        filters: dict[str, Any] = {}
        for key in ("district", "street", "grid_id", "date", "slot", "state", "limit"):
            val = params.get(key)
            if val is not None and val != "":
                filters[key] = val

        ports = self._get_ports()
        from app.agents.hive.mysql_ro import (
            DataSourceTimeoutError,
            DataSourceUnavailableError,
        )

        try:
            res = await ports.realtime_read(query, filters)  # type: ignore[arg-type]
        except DataSourceTimeoutError as exc:
            return {
                "rows": [],
                "row_count": 0,
                "window_start": None,
                "window_end": None,
                "date": None,
                "slot": None,
                "updated_at": None,
                "stale": True,
                "connected": False,
                "source": "cpw_app.rt_grid_15min",
                "mode": "real",
                "data_time": None,
                "elapsed_ms": 0.0,
                "status": "timeout",
                "error": str(exc),
            }
        except DataSourceUnavailableError as exc:
            return {
                "rows": [],
                "row_count": 0,
                "window_start": None,
                "window_end": None,
                "date": None,
                "slot": None,
                "updated_at": None,
                "stale": True,
                "connected": False,
                "source": "cpw_app.rt_grid_15min",
                "mode": "real",
                "data_time": None,
                "elapsed_ms": 0.0,
                "status": "unavailable",
                "error": str(exc),
            }

        rows = sanitize_rows(list(res.get("rows") or []))
        window_start = None
        window_end = None
        updated_at = None
        date_val = None
        slot_val = None
        stale = res.get("stream_state") == "stale"
        connected = res.get("stream_state") not in ("waiting", "stale")

        if rows:
            ref = rows[-1] if query == "timeseries" else rows[0]
            window_start = ref.get("window_start")
            window_end = ref.get("window_end")
            updated_at = ref.get("updated_at") or ref.get("created_at")
            stale = bool(ref.get("stale", False))
            date_val = ref.get("date")
            slot_raw = ref.get("slot")
            slot_val = int(slot_raw) if slot_raw is not None else None
            if (date_val is None or slot_val is None) and window_start:
                derived_date, derived_slot = _derive_date_slot_from_window(window_start)
                if date_val is None:
                    date_val = derived_date
                if slot_val is None:
                    slot_val = derived_slot
            connected = bool(res.get("connected", not stale))
        elif "connected" in res:
            connected = bool(res.get("connected"))

        return {
            "rows": rows,
            "row_count": len(rows),
            "window_start": window_start,
            "window_end": window_end,
            "date": date_val,
            "slot": slot_val,
            "updated_at": updated_at,
            "stale": stale,
            "stream_state": res.get("stream_state"),
            "run_id": res.get("run_id"),
            "connected": connected,
            "truncated": bool(res.get("truncated") or len(rows) > 500),
            "source": str(res.get("source") or "cpw_app.rt_grid_15min"),
            "mode": str(res.get("mode") or "real"),
            "data_time": res.get("data_time") or window_start,
            "elapsed_ms": float(sanitize_value(res.get("elapsed_ms")) or 0.0),
            "status": "ok" if rows else "empty",
        }


class ForecastLookupTool(BaseAgentTool):
    tool_name = "forecast_lookup"
    input_schema = {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "enum": list(get_args(ForecastReadKind)),
            },
            "date": {"type": "string"},
            "slot": {"type": "integer", "minimum": 1, "maximum": 96},
            "from_slot": {"type": "integer", "minimum": 1, "maximum": 96},
            "horizon": {"type": "integer", "minimum": 1, "maximum": 4},
            "issued_before": {"type": "string", "format": "date-time"},
            "scope": {"type": "string", "enum": ["city", "district", "street", "grid"]},
            "experiment": {"type": "string", "enum": ["rolling", "blind"]},
            "id": {"type": "string"},
            "district": {"type": "string"},
            "street": {"type": "string"},
            "grid_id": {"type": "string"},
        },
        "required": ["query"],
    }

    async def _fallback_historical_mean_via_select(
        self,
        ports: DataSourcePorts,
        query: str,
        target_date: str,
        target_slots: list[int],
        filters: dict[str, Any],
    ) -> dict[str, Any]:
        """Fallback historical same-slot mean baseline via `ports.select` on MySQL 1146."""
        baseline_start = "2026-09-02"
        baseline_end = "2026-09-04"

        if query == "overview":
            clauses = ["(p.date BETWEEN :p1 AND :p2 OR p.date = :p3)", "p.missing_power = 0"]
            qparams: dict[str, Any] = {
                "p1": baseline_start,
                "p2": baseline_end,
                "p3": target_date,
            }
            idx = 4
            scope_parts: list[str] = []
            for col_expr, key in (
                ("g.district", "district"),
                ("g.street", "street"),
                ("p.grid_id", "grid_id"),
            ):
                if filters.get(key):
                    clauses.append(f"{col_expr} = :p{idx}")
                    qparams[f"p{idx}"] = filters[key]
                    scope_parts.append(str(filters[key]))
                    idx += 1
            scope_label = "/".join(scope_parts) if scope_parts else str(filters.get("scope") or "city")
            sql_ov = (
                "SELECT sub.slot, "
                "AVG(CASE WHEN sub.date BETWEEN :p1 AND :p2 THEN sub.slot_load_kw END) AS predicted_kw, "
                "MAX(CASE WHEN sub.date = :p3 THEN sub.slot_load_kw END) AS actual_kw "
                "FROM ("
                "  SELECT p.date, p.slot, SUM(p.charge_load_kw) AS slot_load_kw "
                "  FROM dws_panel AS p "
                "  JOIN dim_grid AS g ON p.grid_id = g.grid_id "
                f"  WHERE {' AND '.join(clauses)} "
                "  GROUP BY p.date, p.slot"
                ") AS sub "
                "GROUP BY sub.slot ORDER BY sub.slot ASC LIMIT 96"
            )
            sel = await ports.select("mysql", sql_ov, qparams, limit=96)
            slot_rows = list(sel.get("rows") or [])
            paired = [
                (float(r["actual_kw"]), float(r["predicted_kw"]))
                for r in slot_rows
                if r.get("actual_kw") is not None and r.get("predicted_kw") is not None
            ]
            if paired:
                metrics = compute_metrics([a for a, _ in paired], [p for _, p in paired])
                rows = [
                    {
                        "date": target_date,
                        "model_name": "grid_slot_mean",
                        "evaluation_scope": scope_label,
                        "wape": round(metrics["wape"], 6),
                        "mae_kw": round(metrics["mae"], 2),
                        "rmse_kw": round(metrics["rmse"], 2),
                        "baseline_wape": round(metrics["wape"], 6),
                        "valid_count": len(paired),
                        "placeholder": True,
                        "source_note": FORECAST_MISSING_TABLE_NOTE,
                    }
                ]
            else:
                pred_vals = [float(r["predicted_kw"]) for r in slot_rows if r.get("predicted_kw") is not None]
                rows = (
                    [
                        {
                            "date": target_date,
                            "model_name": "grid_slot_mean",
                            "evaluation_scope": scope_label,
                            "wape": None,
                            "mae_kw": None,
                            "rmse_kw": None,
                            "baseline_wape": None,
                            "avg_predicted_kw": round(sum(pred_vals) / len(pred_vals), 2) if pred_vals else None,
                            "valid_count": len(pred_vals),
                            "placeholder": True,
                            "source_note": FORECAST_MISSING_TABLE_NOTE,
                        }
                    ]
                    if slot_rows
                    else []
                )
            return {
                "rows": rows,
                "source": FORECAST_MISSING_TABLE_SOURCE,
                "data_time": target_date,
                "mode": "placeholder",
                "elapsed_ms": float(sel.get("elapsed_ms") or 0.0),
                "placeholder": True,
                "source_note": FORECAST_MISSING_TABLE_NOTE,
            }

        if query == "series":
            clauses = ["p.date BETWEEN :p1 AND :p2", "p.missing_power = 0"]
            qparams = {"p1": baseline_start, "p2": baseline_end}
            idx = 3
            for col_expr, key in (
                ("g.district", "district"),
                ("g.street", "street"),
                ("p.grid_id", "grid_id"),
            ):
                if filters.get(key):
                    clauses.append(f"{col_expr} = :p{idx}")
                    qparams[f"p{idx}"] = filters[key]
                    idx += 1
            sql_series = (
                "SELECT sub.slot, AVG(sub.slot_load_kw) AS predicted_kw "
                "FROM ("
                "  SELECT p.date, p.slot, SUM(p.charge_load_kw) AS slot_load_kw "
                "  FROM dws_panel AS p "
                "  JOIN dim_grid AS g ON p.grid_id = g.grid_id "
                f"  WHERE {' AND '.join(clauses)} "
                "  GROUP BY p.date, p.slot"
                ") AS sub "
                "GROUP BY sub.slot ORDER BY sub.slot ASC LIMIT 96"
            )
            sel = await ports.select("mysql", sql_series, qparams, limit=96)
            rows = [
                {
                    **dict(r),
                    "date": target_date,
                    "model_name": "grid_slot_mean",
                    "placeholder": True,
                    "source_note": FORECAST_MISSING_TABLE_NOTE,
                }
                for r in (sel.get("rows") or [])
            ]
            return {
                "rows": rows,
                "source": FORECAST_MISSING_TABLE_SOURCE,
                "data_time": target_date,
                "mode": "placeholder",
                "elapsed_ms": float(sel.get("elapsed_ms") or 0.0),
                "placeholder": True,
                "source_note": FORECAST_MISSING_TABLE_NOTE,
            }

        eff_slots = target_slots or [73, 74, 75, 76]
        clauses = ["p.date BETWEEN :p1 AND :p2"]
        qparams = {"p1": baseline_start, "p2": baseline_end}
        idx = 3
        slot_ph: list[str] = []
        for s in eff_slots:
            slot_ph.append(f":p{idx}")
            qparams[f"p{idx}"] = int(s)
            idx += 1
        clauses.append(f"p.slot IN ({', '.join(slot_ph)})")
        for col_expr, key in (
            ("g.district", "district"),
            ("g.street", "street"),
            ("p.grid_id", "grid_id"),
        ):
            if filters.get(key):
                clauses.append(f"{col_expr} = :p{idx}")
                qparams[f"p{idx}"] = filters[key]
                idx += 1
        sql_baseline = (
            "SELECT "
            "p.slot AS target_slot, "
            "p.grid_id, g.district, g.street, g.lng, g.lat, "
            "AVG(CASE WHEN p.missing_power = 0 THEN p.charge_load_kw END) AS predicted_charge_load_kw, "
            "AVG(CASE WHEN p.missing_vehicle = 0 THEN p.charging_veh_count END) AS predicted_charging_veh_count, "
            "COALESCE(pi.capacity_kw, AVG(p.capacity_kw), 0) AS capacity_kw, "
            "COALESCE(pi.pile_count, 0) AS pile_count "
            "FROM dws_panel AS p "
            "JOIN dim_grid AS g ON p.grid_id = g.grid_id "
            "LEFT JOIN ("
            "  SELECT grid_id, SUM(rated_power_kw) AS capacity_kw, COUNT(*) AS pile_count "
            "  FROM dim_pile_info GROUP BY grid_id"
            ") AS pi ON p.grid_id = pi.grid_id "
            f"WHERE {' AND '.join(clauses)} "
            "GROUP BY p.slot, p.grid_id, g.district, g.street, g.lng, g.lat, pi.capacity_kw, pi.pile_count "
            "ORDER BY p.slot ASC, predicted_charge_load_kw DESC LIMIT 500"
        )
        sel = await ports.select("mysql", sql_baseline, qparams, limit=500)
        rows = [
            {
                **dict(r),
                "target_date": target_date,
                "date": target_date,
                "model_name": "grid_slot_mean",
                "placeholder": True,
                "source_note": FORECAST_MISSING_TABLE_NOTE,
            }
            for r in (sel.get("rows") or [])
        ]
        return {
            "rows": rows,
            "source": FORECAST_MISSING_TABLE_SOURCE,
            "data_time": target_date,
            "mode": "placeholder",
            "elapsed_ms": float(sel.get("elapsed_ms") or 0.0),
            "placeholder": True,
            "source_note": FORECAST_MISSING_TABLE_NOTE,
        }

    async def _read(self, params: dict[str, Any]) -> dict[str, Any]:
        query = str(params.get("query") or "overview").strip()
        if query not in get_args(ForecastReadKind):
            return {
                "rows": [],
                "row_count": 0,
                "target_date": None,
                "target_slots": [],
                "model_name": "unknown",
                "placeholder": False,
                "baseline_note": "",
                "warnings": [],
                "source": "forecast_lookup",
                "mode": "real",
                "data_time": None,
                "elapsed_ms": 0.0,
                "status": "invalid_params",
                "error": f"不支持的预测查询类型: {query!r}",
            }

        filters: dict[str, Any] = {}
        for key in ("date", "slot", "from_slot", "horizon", "scope", "id", "district", "street", "grid_id", "issued_before", "experiment"):
            val = params.get(key)
            if val is not None and val != "":
                filters[key] = val

        scope = filters.get("scope")
        scope_id = filters.get("id")
        if scope == "district" and scope_id and not filters.get("district"):
            filters["district"] = scope_id
        elif scope == "street" and scope_id and not filters.get("street"):
            filters["street"] = scope_id
        elif scope == "grid" and scope_id and not filters.get("grid_id"):
            filters["grid_id"] = scope_id
        if query == "series" and not scope:
            for key, name in (("grid_id", "grid"), ("street", "street"), ("district", "district")):
                if filters.get(key):
                    filters.update(scope=name, id=filters[key])
                    break

        settings = get_agent_settings()
        overload_ratio = settings.forecast_overload_ratio
        queue_ratio = settings.forecast_queue_ratio

        target_date = str(filters.get("date") or "2026-09-07")
        if query == "alerts":
            slot = filters.pop("slot", None)
            filters.setdefault("from_slot", slot or 73)
            filters.setdefault("horizon", 1 if slot else 4)
        elif query in ("grid", "heatmap"):
            filters.setdefault("slot", filters.get("from_slot") or 73)
            filters["horizon"] = 1
        if filters.get("slot") is not None:
            target_slots = [int(filters["slot"])]
        elif filters.get("from_slot") is not None:
            start = int(filters["from_slot"])
            horizon = max(1, min(4, int(filters.get("horizon") or 4)))
            target_slots = [s for s in range(start, start + horizon) if 1 <= s <= 96]
        else:
            target_slots = []

        ports = self._get_ports()
        from app.agents.hive.mysql_ro import (
            DataSourceTimeoutError,
            DataSourceUnavailableError,
        )

        try:
            res = await ports.forecast_read(query, filters)  # type: ignore[arg-type]
        except DataSourceTimeoutError as exc:
            return {
                "rows": [],
                "row_count": 0,
                "target_date": target_date,
                "target_slots": target_slots,
                "model_name": "unknown",
                "placeholder": False,
                "baseline_note": "",
                "warnings": [],
                "overload_threshold": overload_ratio,
                "queue_threshold": queue_ratio,
                "source": "cpw_app.ads_forecast",
                "mode": "real",
                "data_time": target_date,
                "elapsed_ms": 0.0,
                "status": "timeout",
                "error": str(exc),
            }
        except Exception as exc:
            if is_mysql_missing_table_error(exc) and query != "published":
                try:
                    res = await self._fallback_historical_mean_via_select(
                        ports,
                        query,
                        target_date,
                        target_slots,
                        filters,
                    )
                except DataSourceTimeoutError as fb_exc:
                    return {
                        "rows": [],
                        "row_count": 0,
                        "target_date": target_date,
                        "target_slots": target_slots,
                        "model_name": "grid_slot_mean",
                        "placeholder": True,
                        "baseline_note": FORECAST_MISSING_TABLE_NOTE,
                        "warnings": [],
                        "overload_threshold": overload_ratio,
                        "queue_threshold": queue_ratio,
                        "source": FORECAST_MISSING_TABLE_SOURCE,
                        "mode": "placeholder",
                        "data_time": target_date,
                        "elapsed_ms": 0.0,
                        "status": "timeout",
                        "error": str(fb_exc),
                    }
                except DataSourceUnavailableError as fb_exc:
                    return {
                        "rows": [],
                        "row_count": 0,
                        "target_date": target_date,
                        "target_slots": target_slots,
                        "model_name": "grid_slot_mean",
                        "placeholder": True,
                        "baseline_note": FORECAST_MISSING_TABLE_NOTE,
                        "warnings": [],
                        "overload_threshold": overload_ratio,
                        "queue_threshold": queue_ratio,
                        "source": FORECAST_MISSING_TABLE_SOURCE,
                        "mode": "placeholder",
                        "data_time": target_date,
                        "elapsed_ms": 0.0,
                        "status": "unavailable",
                        "error": str(fb_exc),
                    }
            elif isinstance(exc, DataSourceUnavailableError):
                return {
                    "rows": [],
                    "row_count": 0,
                    "target_date": target_date,
                    "target_slots": target_slots,
                    "model_name": "unknown",
                    "placeholder": False,
                    "baseline_note": "",
                    "warnings": [],
                    "overload_threshold": overload_ratio,
                    "queue_threshold": queue_ratio,
                    "source": "cpw_app.ads_forecast",
                    "mode": "real",
                    "data_time": target_date,
                    "elapsed_ms": 0.0,
                    "status": "unavailable",
                    "error": str(exc),
                }
            else:
                raise

        rows = sanitize_rows(list(res.get("rows") or []))
        source = str(res.get("source") or "cpw_app.ads_forecast")

        if query == "published":
            # P4 also serves backtests. Only expose information known at prediction time to the risk analysis.
            for row in rows:
                for field in ("actual_kw", "error_kw"):
                    row.pop(field, None)
        if query == "series" and filters.get("slot") is not None:
            rows = [r for r in rows if r.get("slot") == int(filters["slot"])]
        for row in rows:
            if query in ("grid", "series"):
                actual = row.get("actual_kw")
                predicted = row.get("predicted_kw", row.get("predicted_charge_load_kw"))
                row["error_kw"] = (
                    float(predicted) - float(actual)
                    if actual is not None and predicted is not None else None
                )
            if row.get("overload_threshold") is not None:
                overload_ratio = float(row["overload_threshold"])
            if row.get("queue_threshold") is not None:
                queue_ratio = float(row["queue_threshold"])
            if row.get("rule_id") == "F-OVERLOAD" and row.get("threshold") is not None:
                overload_ratio = float(row["threshold"])
            if row.get("rule_id") == "F-QUEUE" and row.get("threshold") is not None:
                queue_ratio = float(row["threshold"])
        thresholds = WarningThreshold(overload_ratio=overload_ratio, queue_ratio=queue_ratio)

        # The service evaluates enabled rules at the requested issuance time.
        # Only older baseline adapters need a local threshold calculation.
        warnings: list[dict[str, Any]] = []
        for row in rows:
            if "grid_id" not in row or query not in ("heatmap", "grid", "alerts"):
                continue
            row.setdefault("target_date", row.get("date") or target_date)
            row.setdefault("target_slot", row.get("slot"))
            pred_load_raw = row.get("predicted_charge_load_kw")
            if pred_load_raw is None:
                pred_load_raw = row.get("charge_load")
            pred_load = float(pred_load_raw) if pred_load_raw is not None else None
            cap_raw = row.get("capacity_kw")
            cap = float(cap_raw) if cap_raw is not None else 0.0
            pred_veh_raw = row.get("predicted_charging_veh_count")
            pred_veh = float(pred_veh_raw) if pred_veh_raw is not None else None
            pile_raw = row.get("pile_count")
            pile_cnt = int(pile_raw) if pile_raw is not None else 0

            risk = row.get("risk") or evaluate_grid_warning(pred_load, cap, pred_veh, pile_cnt, thresholds)
            row["risk"] = risk
            row.setdefault("overload_threshold", overload_ratio)
            row.setdefault("queue_threshold", queue_ratio)

            if risk in ("overload", "queue"):
                rule_id = "F-OVERLOAD" if risk == "overload" else "F-QUEUE"
                warnings.append(
                    {
                        "grid_id": row.get("grid_id"),
                        "district": row.get("district"),
                        "street": row.get("street"),
                        "target_date": row.get("target_date") or row.get("date") or target_date,
                        "target_slot": row.get("target_slot") or row.get("slot"),
                        "risk": risk,
                        "rule_id": rule_id,
                        "level": "p0" if risk == "overload" else "p1",
                        "predicted_charge_load_kw": pred_load,
                        "capacity_kw": cap,
                        "predicted_charging_veh_count": pred_veh,
                        "pile_count": pile_cnt,
                        "overload_threshold": row["overload_threshold"],
                        "queue_threshold": row["queue_threshold"],
                        "model_name": row.get("model_name"),
                        "issued_at": row.get("issued_at"),
                    }
                )

        if not target_slots and rows:
            derived = []
            for r in rows:
                s = r.get("target_slot") or r.get("slot")
                if s is not None and int(s) not in derived:
                    derived.append(int(s))
            target_slots = derived

        models = list(dict.fromkeys(str(r["model_name"]) for r in rows if r.get("model_name")))
        model_name = " / ".join(models) or "unknown"
        if model_name == "unknown" and "grid_slot_mean" in source:
            model_name = "grid_slot_mean"

        placeholder = any(bool(r.get("placeholder", False)) for r in rows) or bool(res.get("placeholder", False))
        baseline_note = str(res.get("baseline_note") or res.get("source_note") or "")
        if not baseline_note:
            for r in rows:
                if r.get("source_note"):
                    baseline_note = str(r["source_note"])
                    break
        if not baseline_note and ("grid_slot_mean" in models or model_name == "grid_slot_mean" or "历史同段均值基线" in source):
            baseline_note = "历史同段均值基线"
        if model_name == "unknown" and ("历史同段均值基线" in source or "历史同段均值基线" in baseline_note):
            model_name = "grid_slot_mean"

        return {
            "rows": rows,
            "row_count": len(rows),
            "target_date": target_date,
            "target_slots": target_slots,
            "model_name": model_name,
            "placeholder": placeholder,
            "truncated": bool(res.get("truncated") or len(rows) > 500),
            "baseline_note": baseline_note,
            "warnings": warnings,
            "overload_threshold": overload_ratio,
            "queue_threshold": queue_ratio,
            "source": source,
            "mode": "placeholder" if placeholder else str(res.get("mode") or "real"),
            "data_time": res.get("data_time") or (target_date if rows and query != "rules" else None),
            "elapsed_ms": float(sanitize_value(res.get("elapsed_ms")) or 0.0),
            "status": "ok" if rows else "empty",
        }


# Backward-compatible import alias: the implementation is a shared read-only SQL tool.
HiveQueryTool = SqlQueryTool


def build_default_tool_registry(ports: DataSourcePorts | None = None) -> dict[str, BaseAgentTool]:
    """Instantiate the 4 standard backend-registered Agent tools."""
    tools: tuple[BaseAgentTool, ...] = (
        SqlQueryTool(ports=ports),
        HBaseLookupTool(ports=ports),
        RealtimeStatsTool(ports=ports),
        ForecastLookupTool(ports=ports),
    )
    return {t.tool_name: t for t in tools}


__all__ = [
    "BaseAgentTool",
    "ForecastLookupTool",
    "HBaseLookupTool",
    "HiveQueryTool",
    "LEGACY_SQL_TOOL_NAME",
    "RealtimeStatsTool",
    "SQL_TOOL_NAME",
    "SQL_TOOL_NAMES",
    "SqlQueryTool",
    "ToolSourceStatus",
    "build_default_tool_registry",
    "canonical_tool_name",
    "is_sql_tool",
    "resolve_sql_tool",
]
