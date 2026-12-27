"""Read-only MySQL adapter implementing `DataSourcePorts` (Owned by Role C, v1.2 §7.2).

Uses `cpw_ro` credentials from `AgentSettings`, enforces `SET SESSION TRANSACTION READ ONLY`,
`SET SESSION MAX_EXECUTION_TIME`, `asyncio.Semaphore`, `asyncio.to_thread`, and `validate_sql_ast`.
Never fabricates rows or emits NaN/Inf; raises explicit `DataSourceUnavailableError` or
`DataSourceTimeoutError` when the backing database is unreachable, denies access, or times out.
"""

from __future__ import annotations

import asyncio
import math
import re
import socket
import time
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from weakref import WeakKeyDictionary

import pymysql
import sqlglot
from pymysql.cursors import DictCursor
from sqlglot import exp

from app.agents.guard import validate_sql_ast
from app.agents.settings import AgentSettings, get_agent_settings
from app.data_sources.mysql_repo import (
    FORECAST_MISSING_TABLE_NOTE,
    FORECAST_MISSING_TABLE_SOURCE,
    is_mysql_missing_table_error,
)
from app.data_sources.ports import (
    ForecastReadKind,
    PortQueryResult,
    RealtimeReadKind,
    SqlEngine,
)
from app.schemas.common import SHANGHAI_TZ
from app.services.forecast.metrics import compute_metrics


class DataSourceUnavailableError(RuntimeError):
    """Raised when MySQL / Hive / HBase is unreachable or refuses credentials."""


class MissingTableError(DataSourceUnavailableError):
    """Raised when MySQL reports Error 1146 (Table '...' doesn't exist)."""


class DataSourceTimeoutError(TimeoutError):
    """Raised when query execution exceeds the configured timeout."""


_MYSQL_TIMEOUT_ERRNOS = frozenset({1317, 2013, 3024})
_QUOTE_OR_PARAM_RE = re.compile(
    r"('(?:\\.|''|[^'])*'|\"(?:\\.|\"\"|[^\"])*\"|`(?:``|[^`])*`|:([A-Za-z_][A-Za-z0-9_]*))"
)


def _escape_quoted_percents(sql: str) -> str:
    def _repl(match: re.Match[str]) -> str:
        token = match.group(0)
        if token.startswith(("'", '"')):
            return token.replace("%", "%%")
        return token

    return _QUOTE_OR_PARAM_RE.sub(_repl, sql)


def _bind_sql_params(
    sql: str,
    params: Mapping[str, Any] | Sequence[Any],
) -> tuple[str, dict[str, Any] | tuple[Any, ...]]:
    """Convert `:name` placeholders outside quoted literals for PyMySQL execution.

    When `bound_params` is non-empty, PyMySQL's `Cursor.mogrify()` runs Python `%`
    formatting over the entire SQL string, so literal `%` characters inside quoted
    strings (e.g. `DATE_FORMAT(..., '%Y-%m-%d')`, `LIKE '%...'`) are escaped as `%%`.
    """
    if isinstance(params, Mapping):
        def _repl_mapping(match: re.Match[str]) -> str:
            pname = match.group(2)
            if pname is None:
                return match.group(0)
            return f"%({pname})s"

        bound_sql = _QUOTE_OR_PARAM_RE.sub(_repl_mapping, sql)
        bound_dict = dict(params)
        if bound_dict:
            bound_sql = _escape_quoted_percents(bound_sql)
        return bound_sql, bound_dict

    seq = tuple(params) if params else ()
    ordered_values: list[Any] = []
    seq_idx = 0

    def _repl_seq(match: re.Match[str]) -> str:
        nonlocal seq_idx
        pname = match.group(2)
        if pname is None:
            return match.group(0)
        p_match = re.fullmatch(r"p(\d+)", pname)
        if p_match:
            pos = int(p_match.group(1)) - 1
            if 0 <= pos < len(seq):
                ordered_values.append(seq[pos])
            else:
                raise ValueError(f"Missing positional SQL parameter for :{pname}")
        else:
            if seq_idx >= len(seq):
                raise ValueError(f"Missing positional SQL parameter for :{pname}")
            ordered_values.append(seq[seq_idx])
            seq_idx += 1
        return "%s"

    bound_sql = _QUOTE_OR_PARAM_RE.sub(_repl_seq, sql)
    bound_tuple = tuple(ordered_values) if ordered_values else seq
    if bound_tuple:
        bound_sql = _escape_quoted_percents(bound_sql)
    return bound_sql, bound_tuple


def _normalize_cell(value: Any) -> Any:
    if isinstance(value, Decimal):
        fval = float(value)
        return fval if math.isfinite(fval) else None
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, datetime):
        return value.isoformat(sep=" ", timespec="seconds")
    if isinstance(value, date):
        return value.isoformat()
    return value


def _normalize_rows(raw_rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [{k: _normalize_cell(v) for k, v in row.items()} for row in raw_rows]


def _extract_tables_label(sql: str) -> str:
    try:
        tree = sqlglot.parse_one(sql, read="mysql")
    except Exception:
        return "cpw_app"
    seen: list[str] = []
    for tbl in tree.find_all(exp.Table):
        name = tbl.name
        if name and name not in seen:
            seen.append(name)
    if not seen:
        return "cpw_app"
    return ", ".join(f"cpw_app.{name}" for name in seen)


def _compute_stale(updated_at_val: Any, threshold_sec: int) -> bool:
    if updated_at_val is None:
        return True
    try:
        if isinstance(updated_at_val, datetime):
            dt = updated_at_val
        else:
            dt = datetime.fromisoformat(str(updated_at_val).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=SHANGHAI_TZ)
        age_sec = (datetime.now(SHANGHAI_TZ) - dt).total_seconds()
        return age_sec > float(threshold_sec)
    except Exception:
        return True


class AgentPorts:
    """Concrete read-only `DataSourcePorts` implementation for Role C Agents."""

    def __init__(self, settings: AgentSettings | None = None) -> None:
        self.settings = settings or get_agent_settings()
        self._loop_semaphores: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
            WeakKeyDictionary()
        )

    def _get_semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        sem = self._loop_semaphores.get(loop)
        if sem is None:
            sem = asyncio.Semaphore(max(1, int(self.settings.chat_max_concurrency)))
            self._loop_semaphores[loop] = sem
        return sem

    def _execute_ro_sync(
        self,
        sql: str,
        params: Mapping[str, Any] | Sequence[Any] = (),
        *,
        timeout_s: int = 10,
    ) -> tuple[list[dict[str, Any]], float]:
        t0 = time.perf_counter()
        bound_sql, bound_params = _bind_sql_params(sql, params)
        effective_timeout = max(1, int(timeout_s))
        max_exec_ms = min(
            effective_timeout * 1000,
            max(100, int(self.settings.mysql_max_execution_time_ms)),
        )
        conn = None
        try:
            conn = pymysql.connect(
                host=self.settings.mysql_host,
                port=int(self.settings.mysql_port),
                user=self.settings.mysql_ro_user,
                password=self.settings.mysql_ro_password,
                database=self.settings.mysql_database,
                connect_timeout=max(1, int(self.settings.mysql_connect_timeout_sec)),
                read_timeout=effective_timeout,
                write_timeout=effective_timeout,
                charset="utf8mb4",
                cursorclass=DictCursor,
                autocommit=True,
            )
            with conn.cursor() as cur:
                cur.execute("SET SESSION TRANSACTION READ ONLY")
                cur.execute(f"SET SESSION MAX_EXECUTION_TIME = {max_exec_ms}")
                cur.execute(bound_sql, bound_params if bound_params else None)
                raw = cur.fetchall()
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return _normalize_rows(raw), elapsed_ms
        except (TimeoutError, socket.timeout) as exc:
            raise DataSourceTimeoutError(f"MySQL 只读查询超时（>{effective_timeout}s）") from exc
        except pymysql.err.OperationalError as exc:
            errno = exc.args[0] if exc.args else None
            if errno in _MYSQL_TIMEOUT_ERRNOS or "timeout" in str(exc).lower():
                raise DataSourceTimeoutError(f"MySQL 查询执行超时（errno={errno}）") from exc
            raise DataSourceUnavailableError(
                f"MySQL 只读数据源不可用（{self.settings.mysql_host}:{self.settings.mysql_port}, errno={errno}）"
            ) from exc
        except pymysql.err.ProgrammingError as exc:
            errno = exc.args[0] if exc.args else None
            if is_mysql_missing_table_error(exc):
                raise MissingTableError(
                    f"MySQL 数据表不存在（errno={errno or 1146}）: {exc}"
                ) from exc
            raise DataSourceUnavailableError(
                f"MySQL 只读数据源查询失败（ProgrammingError, errno={errno}）: {exc}"
            ) from exc
        except (pymysql.err.InterfaceError, pymysql.MySQLError, OSError) as exc:
            raise DataSourceUnavailableError(
                f"MySQL 只读数据源连接失败（{type(exc).__name__}）"
            ) from exc
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    async def _run_guarded_sql(
        self,
        sql: str,
        params: Mapping[str, Any] | Sequence[Any] = (),
        *,
        timeout_s: int = 10,
        limit: int = 500,
    ) -> tuple[list[dict[str, Any]], float, str]:
        guard = validate_sql_ast(sql, max_limit=limit)
        if not guard.allowed or not guard.rewritten_sql:
            raise PermissionError(guard.reason or "SQL 未通过只读 AST 安全护栏校验")
        sem = self._get_semaphore()
        async with sem:
            rows, elapsed_ms = await asyncio.to_thread(
                self._execute_ro_sync,
                guard.rewritten_sql,
                params,
                timeout_s=timeout_s,
            )
        return rows, elapsed_ms, guard.rewritten_sql

    async def select(
        self,
        engine: SqlEngine,
        sql: str,
        params: Mapping[str, Any] | Sequence[Any] = (),
        *,
        timeout_s: int = 10,
        limit: int = 500,
    ) -> PortQueryResult:
        if engine == "hive" and not self.settings.hive_enabled:
            raise DataSourceUnavailableError("Hive 集群未配置或不可用（要求 hive 时不静默回退 MySQL）")
        if engine not in ("hive", "mysql"):
            raise ValueError(f"Unsupported SQL engine: {engine}")

        rows, elapsed_ms, rewritten_sql = await self._run_guarded_sql(
            sql,
            params,
            timeout_s=timeout_s,
            limit=limit,
        )
        return PortQueryResult(
            rows=rows,
            source=_extract_tables_label(rewritten_sql),
            data_time=None,
            mode="real",
            elapsed_ms=elapsed_ms,
        )

    async def grid_get(self, grid_id: str) -> PortQueryResult:
        if self.settings.hbase_enabled:
            raise DataSourceUnavailableError("HBase Thrift 适配器尚未启用")
        sql = (
            "SELECT h.date, h.grid_id, d.district, d.street, d.lng, d.lat, "
            "h.energy_kwh, h.avg_charge_load_kw, h.load_ratio, h.avg_veh_count, "
            "h.avg_charging_veh_count, h.pile_count, h.capacity_kw, h.valid_slots "
            "FROM ads_grid_heatmap AS h "
            "JOIN dim_grid AS d ON h.grid_id = d.grid_id "
            "WHERE h.grid_id = :p1 "
            "ORDER BY h.date DESC LIMIT 1"
        )
        rows, elapsed_ms, _ = await self._run_guarded_sql(sql, {"p1": grid_id}, limit=1)
        data_time = str(rows[0]["date"]) if rows and rows[0].get("date") is not None else None
        return PortQueryResult(
            rows=rows,
            source="HBase 未启用，回退 MySQL (cpw_app.ads_grid_heatmap)",
            data_time=data_time,
            mode="real",
            elapsed_ms=elapsed_ms,
        )

    async def street_scan(
        self,
        district: str,
        street: str,
        date: str,
        *,
        daily: bool = False,
    ) -> PortQueryResult:
        if self.settings.hbase_enabled:
            raise DataSourceUnavailableError("HBase Thrift 适配器尚未启用")
        if daily:
            sql = (
                "SELECT date, district, street, energy_kwh, pile_count, capacity_kw, load_ratio "
                "FROM ads_street_daily "
                "WHERE district = :p1 AND street = :p2 AND date = :p3 "
                "LIMIT 1"
            )
            rows, elapsed_ms, _ = await self._run_guarded_sql(
                sql, {"p1": district, "p2": street, "p3": date}, limit=1
            )
            return PortQueryResult(
                rows=rows,
                source="HBase 未启用，回退 MySQL (cpw_app.ads_street_daily)",
                data_time=date,
                mode="real",
                elapsed_ms=elapsed_ms,
            )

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
        rows, elapsed_ms, _ = await self._run_guarded_sql(
            sql, {"p1": district, "p2": street, "p3": date}, limit=96
        )
        return PortQueryResult(
            rows=rows,
            source="HBase 未启用，回退 MySQL (cpw_app.dws_panel)",
            data_time=date,
            mode="real",
            elapsed_ms=elapsed_ms,
        )

    async def realtime_read(
        self,
        kind: RealtimeReadKind | str,
        filters: dict[str, Any] | None = None,
    ) -> PortQueryResult:
        flt = filters or {}
        if kind == "rules":
            sql = (
                "SELECT rule_id, threshold, unit, level, enabled, adjustable, description, updated_at "
                "FROM rt_rule_config ORDER BY rule_id ASC LIMIT 100"
            )
            rows, elapsed_ms, _ = await self._run_guarded_sql(sql, {}, limit=100)
            return PortQueryResult(
                rows=rows,
                source="cpw_app.rt_rule_config",
                data_time=str(rows[0]["updated_at"]) if rows and rows[0].get("updated_at") else None,
                mode="real",
                elapsed_ms=elapsed_ms,
            )

        if kind == "alerts":
            clauses: list[str] = []
            params: dict[str, Any] = {}
            idx = 1
            for col_expr, key in (
                ("d.district", "district"),
                ("d.street", "street"),
                ("a.grid_id", "grid_id"),
                ("a.state", "state"),
            ):
                if flt.get(key):
                    clauses.append(f"{col_expr} = :p{idx}")
                    params[f"p{idx}"] = flt[key]
                    idx += 1
            if flt.get("date"):
                clauses.append(f"DATE(a.window_start) = :p{idx}")
                params[f"p{idx}"] = flt["date"]
                idx += 1
            where_sql = f"WHERE {' AND '.join(clauses)} " if clauses else ""
            lim = min(int(flt.get("limit", 200)), 500)
            sql = (
                "SELECT a.alert_id, a.rule_id, a.window_start, a.window_end, "
                "DATE(a.window_start) AS date, "
                "1 + FLOOR((HOUR(a.window_start) * 60 + MINUTE(a.window_start)) / 15) AS slot, "
                "a.grid_id, d.district, d.street, a.level, a.value, a.threshold, a.state, a.created_at "
                "FROM rt_alert AS a "
                "JOIN dim_grid AS d ON a.grid_id = d.grid_id "
                f"{where_sql}"
                f"ORDER BY a.window_start DESC, a.level ASC, a.alert_id ASC LIMIT {lim}"
            )
            rows, elapsed_ms, _ = await self._run_guarded_sql(sql, params, limit=lim)
            data_time = str(rows[0]["window_start"]) if rows and rows[0].get("window_start") else None
            return PortQueryResult(
                rows=rows,
                source="cpw_app.rt_alert",
                data_time=data_time,
                mode="real",
                elapsed_ms=elapsed_ms,
            )

        # overview or timeseries from rt_grid_15min
        clauses = []
        params = {}
        idx = 1
        for col_expr, key in (
            ("d.district", "district"),
            ("d.street", "street"),
            ("rt.grid_id", "grid_id"),
        ):
            if flt.get(key):
                clauses.append(f"{col_expr} = :p{idx}")
                params[f"p{idx}"] = flt[key]
                idx += 1
        if flt.get("date"):
            clauses.append(f"DATE(rt.window_start) = :p{idx}")
            params[f"p{idx}"] = flt["date"]
            idx += 1
        if flt.get("slot") is not None:
            clauses.append(
                f"(1 + FLOOR((HOUR(rt.window_start) * 60 + MINUTE(rt.window_start)) / 15)) = :p{idx}"
            )
            params[f"p{idx}"] = int(flt["slot"])
            idx += 1
        where_sql = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        order_dir = "ASC" if kind == "timeseries" else "DESC"
        lim = 96 if kind == "timeseries" else 1
        sql = (
            "SELECT "
            "DATE(rt.window_start) AS date, "
            "1 + FLOOR((HOUR(rt.window_start) * 60 + MINUTE(rt.window_start)) / 15) AS slot, "
            "rt.window_start, rt.window_end, "
            "SUM(rt.charge_load_kw) AS charge_load_kw, "
            "SUM(rt.veh_count) AS veh_count, "
            "SUM(rt.charging_veh_count) AS charging_veh_count, "
            "SUM(rt.online_pile_count) AS online_pile_count, "
            "SUM(rt.missing_power) AS missing_power_count, "
            "SUM(rt.missing_vehicle) AS missing_vehicle_count, "
            "COUNT(*) AS grid_count, "
            "MAX(rt.updated_at) AS updated_at "
            "FROM rt_grid_15min AS rt "
            "JOIN dim_grid AS d ON rt.grid_id = d.grid_id "
            f"{where_sql}"
            "GROUP BY rt.window_start, rt.window_end "
            f"ORDER BY rt.window_start {order_dir} LIMIT {lim}"
        )
        rows, elapsed_ms, _ = await self._run_guarded_sql(sql, params, limit=lim)
        for row in rows:
            if row.get("slot") is not None:
                row["slot"] = int(row["slot"])
            row["stale"] = _compute_stale(
                row.get("updated_at"), self.settings.realtime_stale_threshold_sec
            )
        data_time = str(rows[0]["window_start"]) if rows and rows[0].get("window_start") else None
        return PortQueryResult(
            rows=rows,
            source="cpw_app.rt_grid_15min",
            data_time=data_time,
            mode="real",
            elapsed_ms=elapsed_ms,
        )

    async def forecast_read(
        self,
        kind: ForecastReadKind,
        filters: dict[str, Any] | None = None,
    ) -> PortQueryResult:
        flt = filters or {}
        if kind == "rules":
            return PortQueryResult(
                rows=[
                    {
                        "rule_id": "F-OVERLOAD",
                        "level": "p0",
                        "enabled": True,
                        "threshold": self.settings.forecast_overload_ratio,
                        "unit": "ratio",
                        "comparison": ">",
                        "description": "预测功率与额定容量之比",
                        "adjustable": True,
                    },
                    {
                        "rule_id": "F-QUEUE",
                        "level": "p1",
                        "enabled": True,
                        "threshold": self.settings.forecast_queue_ratio,
                        "unit": "ratio",
                        "comparison": ">",
                        "description": "预测充电车数与桩数之比",
                        "adjustable": True,
                    },
                ],
                source="cpw_app.forecast_rules",
                data_time=None,
                mode="real",
                elapsed_ms=0.0,
            )

        target_date = str(flt.get("date") or "2026-09-07")
        missing_table_fallback = False

        # Step 1: Try real forecast rows (placeholder = 0) in tables 16-18
        try:
            if kind == "series":
                sql_real = (
                    "SELECT date, slot, model_name, actual_kw, predicted_kw, lower_kw, upper_kw, "
                    "valid_count, band_method, placeholder "
                    "FROM ads_forecast_series "
                    "WHERE placeholder = 0 AND date = :p1 "
                    "ORDER BY slot ASC LIMIT 96"
                )
                rows, elapsed_ms, _ = await self._run_guarded_sql(
                    sql_real, {"p1": target_date}, limit=96
                )
                if rows:
                    return PortQueryResult(
                        rows=rows,
                        source="cpw_app.ads_forecast_series",
                        data_time=target_date,
                        mode="real",
                        elapsed_ms=elapsed_ms,
                    )
            elif kind == "overview":
                sql_metrics = (
                    "SELECT date, model_name, evaluation_scope, wape, mae_kw, rmse_kw, "
                    "baseline_wape, valid_count, placeholder "
                    "FROM ads_forecast_metrics "
                    "WHERE placeholder = 0 AND date = :p1 "
                    "LIMIT 20"
                )
                rows, elapsed_ms, _ = await self._run_guarded_sql(
                    sql_metrics, {"p1": target_date}, limit=20
                )
                if rows:
                    return PortQueryResult(
                        rows=rows,
                        source="cpw_app.ads_forecast_metrics",
                        data_time=target_date,
                        mode="real",
                        elapsed_ms=elapsed_ms,
                    )
            else:
                # heatmap / grid / alerts from ads_forecast where placeholder = 0
                clauses = ["f.placeholder = 0", "f.data_date = :p1"]
                params: dict[str, Any] = {"p1": target_date}
                idx = 2
                target_slots = _resolve_target_slots(flt)
                slot_placeholders: list[str] = []
                for s in target_slots:
                    slot_placeholders.append(f":p{idx}")
                    params[f"p{idx}"] = int(s)
                    idx += 1
                if slot_placeholders:
                    clauses.append(f"f.slot IN ({', '.join(slot_placeholders)})")
                for col_expr, key in (
                    ("d.district", "district"),
                    ("d.street", "street"),
                    ("f.grid_id", "grid_id"),
                ):
                    if flt.get(key):
                        clauses.append(f"{col_expr} = :p{idx}")
                        params[f"p{idx}"] = flt[key]
                        idx += 1
                sql_real = (
                    "SELECT f.grid_id, d.district, d.street, d.lng, d.lat, "
                    "f.data_date AS target_date, f.slot AS target_slot, "
                    "f.charge_load AS predicted_charge_load_kw, "
                    "f.predicted_charging_veh_count, "
                    "COALESCE(pi.capacity_kw, h.capacity_kw, 0) AS capacity_kw, "
                    "COALESCE(pi.pile_count, h.pile_count, 0) AS pile_count, "
                    "f.model_name, f.issued_at, f.placeholder "
                    "FROM ads_forecast AS f "
                    "JOIN dim_grid AS d ON f.grid_id = d.grid_id "
                    "LEFT JOIN ("
                    "  SELECT grid_id, SUM(rated_power_kw) AS capacity_kw, COUNT(*) AS pile_count "
                    "  FROM dim_pile_info GROUP BY grid_id"
                    ") AS pi ON f.grid_id = pi.grid_id "
                    "LEFT JOIN ads_grid_heatmap AS h ON f.grid_id = h.grid_id AND f.data_date = h.date "
                    f"WHERE {' AND '.join(clauses)} "
                    "ORDER BY f.slot ASC, f.charge_load DESC LIMIT 500"
                )
                rows, elapsed_ms, _ = await self._run_guarded_sql(sql_real, params, limit=500)
                if rows:
                    return PortQueryResult(
                        rows=rows,
                        source="cpw_app.ads_forecast",
                        data_time=target_date,
                        mode="real",
                        elapsed_ms=elapsed_ms,
                    )
        except Exception as exc:
            if is_mysql_missing_table_error(exc):
                missing_table_fallback = True
            else:
                raise

        # Step 2: Real forecast rows empty or table missing (MySQL 1146) -> compute grid_slot_mean from dws_panel
        return await self._compute_grid_slot_mean_baseline(
            kind,
            target_date,
            flt,
            missing_table_fallback=missing_table_fallback,
        )

    async def _compute_grid_slot_mean_baseline(
        self,
        kind: ForecastReadKind,
        target_date: str,
        flt: dict[str, Any],
        *,
        missing_table_fallback: bool = False,
    ) -> PortQueryResult:
        baseline_start = "2026-09-02"
        baseline_end = "2026-09-04"
        placeholder_flag = bool(missing_table_fallback)
        source_label = (
            FORECAST_MISSING_TABLE_SOURCE
            if missing_table_fallback
            else "cpw_app.dws_panel (grid_slot_mean 历史同段均值基线)"
        )
        source_note = FORECAST_MISSING_TABLE_NOTE if missing_table_fallback else "历史同段均值基线"
        result_mode = "placeholder" if missing_table_fallback else "real"

        if kind == "overview":
            clauses = ["(p.date BETWEEN :p1 AND :p2 OR p.date = :p3)", "p.missing_power = 0"]
            params: dict[str, Any] = {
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
                if flt.get(key):
                    clauses.append(f"{col_expr} = :p{idx}")
                    params[f"p{idx}"] = flt[key]
                    scope_parts.append(str(flt[key]))
                    idx += 1
            scope_label = "/".join(scope_parts) if scope_parts else str(flt.get("scope") or "city")
            sql_overview = (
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
                "GROUP BY sub.slot "
                "ORDER BY sub.slot ASC LIMIT 96"
            )
            slot_rows, elapsed_ms, _ = await self._run_guarded_sql(sql_overview, params, limit=96)
            paired = [
                (float(r["actual_kw"]), float(r["predicted_kw"]))
                for r in slot_rows
                if r.get("actual_kw") is not None and r.get("predicted_kw") is not None
            ]
            if paired:
                metrics = compute_metrics([a for a, _ in paired], [p for _, p in paired])
                overview_rows = [
                    {
                        "date": target_date,
                        "model_name": "grid_slot_mean",
                        "evaluation_scope": scope_label,
                        "wape": round(metrics["wape"], 6),
                        "mae_kw": round(metrics["mae"], 2),
                        "rmse_kw": round(metrics["rmse"], 2),
                        "baseline_wape": round(metrics["wape"], 6),
                        "valid_count": len(paired),
                        "placeholder": placeholder_flag,
                        "source_note": source_note,
                    }
                ]
            else:
                pred_vals = [float(r["predicted_kw"]) for r in slot_rows if r.get("predicted_kw") is not None]
                overview_rows = (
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
                            "placeholder": placeholder_flag,
                            "source_note": source_note,
                        }
                    ]
                    if slot_rows
                    else []
                )
            return PortQueryResult(
                rows=overview_rows,
                source=source_label,
                data_time=target_date,
                mode=result_mode,
                elapsed_ms=elapsed_ms,
            )

        if kind == "series":
            clauses = ["p.date BETWEEN :p1 AND :p2", "p.missing_power = 0"]
            params = {"p1": baseline_start, "p2": baseline_end}
            idx = 3
            for col_expr, key in (
                ("g.district", "district"),
                ("g.street", "street"),
                ("p.grid_id", "grid_id"),
            ):
                if flt.get(key):
                    clauses.append(f"{col_expr} = :p{idx}")
                    params[f"p{idx}"] = flt[key]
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
                "GROUP BY sub.slot "
                "ORDER BY sub.slot ASC LIMIT 96"
            )
            rows, elapsed_ms, _ = await self._run_guarded_sql(sql_series, params, limit=96)
            for row in rows:
                row["date"] = target_date
                row["model_name"] = "grid_slot_mean"
                row["placeholder"] = placeholder_flag
                row["source_note"] = source_note
            return PortQueryResult(
                rows=rows,
                source=source_label,
                data_time=target_date,
                mode=result_mode,
                elapsed_ms=elapsed_ms,
            )

        # heatmap / grid / alerts -> grid-slot baseline joined with dim_grid + dim_pile_info
        target_slots = _resolve_target_slots(flt)
        clauses = ["p.date BETWEEN :p1 AND :p2"]
        params = {"p1": baseline_start, "p2": baseline_end}
        idx = 3
        slot_placeholders: list[str] = []
        for s in target_slots:
            slot_placeholders.append(f":p{idx}")
            params[f"p{idx}"] = int(s)
            idx += 1
        if slot_placeholders:
            clauses.append(f"p.slot IN ({', '.join(slot_placeholders)})")
        for col_expr, key in (
            ("g.district", "district"),
            ("g.street", "street"),
            ("p.grid_id", "grid_id"),
        ):
            if flt.get(key):
                clauses.append(f"{col_expr} = :p{idx}")
                params[f"p{idx}"] = flt[key]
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
        rows, elapsed_ms, _ = await self._run_guarded_sql(sql_baseline, params, limit=500)
        for row in rows:
            row["target_date"] = target_date
            row["date"] = target_date
            row["model_name"] = "grid_slot_mean"
            row["placeholder"] = placeholder_flag
            row["source_note"] = source_note
        return PortQueryResult(
            rows=rows,
            source=source_label,
            data_time=target_date,
            mode=result_mode,
            elapsed_ms=elapsed_ms,
        )


def _resolve_target_slots(flt: dict[str, Any]) -> list[int]:
    if flt.get("slot") is not None:
        return [int(flt["slot"])]
    if flt.get("target_slot") is not None:
        return [int(flt["target_slot"])]
    if flt.get("from_slot") is not None:
        start = int(flt["from_slot"])
        horizon = max(1, min(4, int(flt.get("horizon", 4))))
        return [s for s in range(start, start + horizon) if 1 <= s <= 96]
    return [73, 74, 75, 76]


__all__ = [
    "AgentPorts",
    "DataSourceTimeoutError",
    "DataSourceUnavailableError",
    "MissingTableError",
    "_bind_sql_params",
]
