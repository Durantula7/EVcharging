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
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from weakref import WeakKeyDictionary

import pymysql
import sqlglot
from pymysql.cursors import DictCursor
from sqlglot import exp

from app.agents.guard import validate_sql_ast
from app.agents.hive.warehouse import HiveSessionPool, hive_sql, read_hive
from app.agents.runtime.execution import sql_timeout
from app.agents.settings import AgentSettings, get_agent_settings
from app.services.realtime.stream import STATE_SQL, StreamCursor
from app.data_sources.hbase_repo import HBaseRepository
from app.data_sources.mysql_repo import (
    FORECAST_MISSING_TABLE_NOTE,
    FORECAST_MISSING_TABLE_SOURCE,
    is_mysql_missing_table_error,
)
from app.data_sources.ports import (
    SOURCE_SEMANTICS_VERSION,
    ForecastReadKind,
    PortQueryResult,
    RealtimeReadKind,
    SqlEngine,
)
from app.schemas.common import SHANGHAI_TZ
from app.services.forecast.metrics import compute_metrics


class DataSourceUnavailableError(RuntimeError):
    """Raised when MySQL / Hive / HBase is unreachable or refuses credentials."""


class HBaseDisabled(DataSourceUnavailableError):
    """No HBase service configured. Only the authorized caller may choose a different source."""


class HBaseUnreachableError(DataSourceUnavailableError):
    """HBase Thrift transport/endpoint is unreachable (distinct from timeout or rowkey corruption)."""


class MissingTableError(DataSourceUnavailableError):
    """Raised when MySQL reports Error 1146 (Table '...' doesn't exist)."""


class DataSourceTimeoutError(TimeoutError):
    """Raised when query execution exceeds the configured timeout."""


class SqlExecutionError(RuntimeError):
    """Raised when MySQL is reachable but rejects the SQL (syntax, grouping, unknown column)."""


_MYSQL_TIMEOUT_ERRNOS = frozenset({1317, 2013, 3024})
_MYSQL_SQL_EXECUTION_ERRNOS = frozenset({1052, 1054, 1055, 1056, 1064, 1111, 1140, 1241, 1242, 1525})
_MYSQL_ACCESS_ERRNOS = frozenset({1044, 1045, 1049, 1142, 1143})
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


class AgentPorts:
    """Concrete read-only `DataSourcePorts` implementation for Role C Agents."""

    version = SOURCE_SEMANTICS_VERSION

    def __init__(self, settings: AgentSettings | None = None) -> None:
        self.settings = settings or get_agent_settings()
        self._hive_pool = HiveSessionPool(self.settings)
        self._hbase_repo = None
        self._hbase_lock = threading.Lock()
        self._loop_semaphores: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
            WeakKeyDictionary()
        )

    def _reset_hbase_repo(self) -> None:
        with self._hbase_lock:
            repo = self._hbase_repo
            self._hbase_repo = None
        if repo is not None:
            try:
                repo.close()
            except Exception:
                pass

    def _get_semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        sem = self._loop_semaphores.get(loop)
        if sem is None:
            sem = asyncio.Semaphore(max(1, min(4, int(self.settings.chat_max_concurrency))))
            self._loop_semaphores[loop] = sem
        return sem

    def _execute_ro_sync(
        self,
        sql: str,
        params: Mapping[str, Any] | Sequence[Any] = (),
        *,
        timeout_s: float = 10,
    ) -> tuple[list[dict[str, Any]], float]:
        t0 = time.perf_counter()
        bound_sql, bound_params = _bind_sql_params(sql, params)
        effective_timeout = sql_timeout("mysql", self.settings, timeout_s)
        conn = None
        try:
            conn = pymysql.connect(
                host=self.settings.mysql_host,
                port=int(self.settings.mysql_port),
                user=self.settings.mysql_ro_user,
                password=self.settings.mysql_ro_password,
                database=self.settings.mysql_database,
                connect_timeout=min(effective_timeout, max(1, int(self.settings.mysql_connect_timeout_sec))),
                read_timeout=effective_timeout,
                write_timeout=effective_timeout,
                charset="utf8mb4",
                cursorclass=DictCursor,
                autocommit=True,
            )
            with conn.cursor() as cur:
                cur.execute("SET SESSION TRANSACTION READ ONLY")
                remaining_ms = int(1000 * (effective_timeout - (time.perf_counter() - t0)))
                if remaining_ms <= 0:
                    raise TimeoutError()
                max_exec_ms = min(remaining_ms, max(1, int(self.settings.mysql_max_execution_time_ms)))
                cur.execute(f"SET SESSION MAX_EXECUTION_TIME = {max_exec_ms}")
                if time.perf_counter() - t0 >= effective_timeout:
                    raise TimeoutError()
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
            if errno in _MYSQL_SQL_EXECUTION_ERRNOS:
                detail = exc.args[1] if len(exc.args) > 1 else str(exc)
                raise SqlExecutionError(
                    f"MySQL SQL 执行错误（errno={errno}）: {detail}"
                ) from exc
            raise DataSourceUnavailableError(
                f"MySQL 只读数据源不可用（{self.settings.mysql_host}:{self.settings.mysql_port}, errno={errno}）"
            ) from exc
        except pymysql.err.ProgrammingError as exc:
            errno = exc.args[0] if exc.args else None
            if is_mysql_missing_table_error(exc):
                raise MissingTableError(
                    f"MySQL 数据表不存在（errno={errno or 1146}）: {exc}"
                ) from exc
            if errno in _MYSQL_SQL_EXECUTION_ERRNOS or errno not in _MYSQL_ACCESS_ERRNOS:
                detail = exc.args[1] if len(exc.args) > 1 else str(exc)
                raise SqlExecutionError(
                    f"MySQL SQL 执行错误（errno={errno}）: {detail}"
                ) from exc
            raise DataSourceUnavailableError(
                f"MySQL 只读数据源不可用（{self.settings.mysql_host}:{self.settings.mysql_port}, errno={errno}）"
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

    async def _sql_worker(self, deadline: float, execute: Callable, on_start: Callable | None):
        """Count at the driver boundary, after both the semaphore and worker queues."""
        def run():
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError()
            if on_start:
                left = min(left, on_start())
            return execute(left)

        async with asyncio.timeout_at(deadline), self._get_semaphore():
            return await asyncio.to_thread(run)

    async def _run_guarded_sql(
        self,
        sql: str,
        params: Mapping[str, Any] | Sequence[Any] = (),
        *,
        timeout_s: float = 10,
        limit: int = 500,
        _on_start: Callable | None = None,
    ) -> tuple[list[dict[str, Any]], float, str]:
        deadline = time.monotonic() + sql_timeout("mysql", self.settings, timeout_s)
        guard = validate_sql_ast(sql, max_limit=limit)
        if not guard.allowed or not guard.rewritten_sql:
            raise PermissionError(guard.reason or "SQL 未通过只读 AST 安全护栏校验")
        try:
            rows, elapsed_ms = await self._sql_worker(
                deadline, lambda left: self._execute_ro_sync(guard.rewritten_sql, params, timeout_s=left), _on_start
            )
        except TimeoutError as exc:
            raise DataSourceTimeoutError("MySQL 查询执行超时") from exc
        return rows, elapsed_ms, guard.rewritten_sql

    async def select(
        self,
        engine: SqlEngine,
        sql: str,
        params: Mapping[str, Any] | Sequence[Any] = (),
        *,
        timeout_s: float = 10,
        limit: int = 500,
        _on_start: Callable | None = None,
    ) -> PortQueryResult:
        limit = min(500, max(1, int(limit)))
        if engine == "hive":
            deadline = time.monotonic() + sql_timeout("hive", self.settings, timeout_s)
            if not self.settings.hive_enabled:
                raise DataSourceUnavailableError("Hive 集群未配置或不可用（要求 hive 时不静默回退 MySQL）")
            try:
                rendered = hive_sql(sql, params, limit)
                bound, values = _bind_sql_params(rendered, params)
                rows, elapsed = await self._sql_worker(
                    deadline,
                    lambda left: read_hive(self.settings, bound, values, left, limit, self._hive_pool),
                    _on_start,
                )
            except TimeoutError as exc:
                raise DataSourceTimeoutError("Hive 查询执行超时") from exc
            except PermissionError:
                raise
            except (ValueError, sqlglot.errors.SqlglotError) as exc:
                raise SqlExecutionError("Hive 方言、列名或查询参数校验失败") from exc
            except Exception as exc:
                if "timed out" in str(exc).lower() or "timeout" in str(exc).lower():
                    raise DataSourceTimeoutError("Hive 只读连接超时") from exc
                raise DataSourceUnavailableError(f"HiveServer2 查询失败（{type(exc).__name__}）") from exc
            return PortQueryResult(rows=_normalize_rows(rows[:limit]), engine="hive", sql=rendered,
                                   source="HiveServer2 " + _extract_tables_label(sql), data_time=None,
                                   mode="real", elapsed_ms=elapsed, truncated=len(rows) > limit)
        if engine not in ("hive", "mysql"):
            raise ValueError(f"Unsupported SQL engine: {engine}")

        rows, elapsed_ms, rewritten_sql = await self._run_guarded_sql(
            sql,
            params,
            timeout_s=timeout_s,
            limit=limit,
            _on_start=_on_start,
        )
        return PortQueryResult(
            rows=rows,
            engine="mysql",
            source=_extract_tables_label(rewritten_sql),
            data_time=None,
            mode="real",
            elapsed_ms=elapsed_ms,
        )

    def _open_hbase_repo_locked(self) -> tuple[HBaseRepository, float, bool]:
        """Create/warm the shared HBase repository while the caller holds ``_hbase_lock``."""
        settings = self.settings
        repo = self._hbase_repo
        reused = repo is not None and bool(getattr(repo, "connected", False))
        if repo is None:
            repo = HBaseRepository(True, settings.hbase_thrift_host, settings.hbase_thrift_port,
                                   settings.hbase_namespace, timeout_ms=10000)
            self._hbase_repo = repo
        connect_ms = 0.0
        if not reused:
            started = time.perf_counter()
            try:
                repo.warm()
            except Exception:
                try:
                    repo.close()
                finally:
                    self._hbase_repo = None
                raise
            connect_ms = round((time.perf_counter() - started) * 1000.0, 2)
        return repo, connect_ms, reused

    async def prewarm_hbase(self, timeout_s: float = 5.0) -> dict[str, Any]:
        """Best-effort warm-up; never raises and never returns business data."""
        if not self.settings.hbase_enabled:
            return {"ok": False, "reason": "disabled", "connect_ms": 0.0, "elapsed_ms": 0.0}
        started = time.perf_counter()

        def warm():
            with self._hbase_lock:
                repo = self._hbase_repo
                if repo is not None and bool(getattr(repo, "connected", False)):
                    return True, 0.0
                _, connect_ms, reused = self._open_hbase_repo_locked()
                return reused, connect_ms

        try:
            async with self._get_semaphore():
                reused, connect_ms = await asyncio.wait_for(asyncio.to_thread(warm), timeout_s)
        except Exception as exc:  # noqa: BLE001 - warm-up must never break startup/chat
            self._reset_hbase_repo()
            return {"ok": False, "reason": type(exc).__name__, "connect_ms": 0.0,
                    "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2)}
        if connect_ms >= 5.0:
            try:
                from app.agents.query.routing import record_latency

                record_latency("hbase", connect_ms, "hbase:connect")
            except Exception:  # noqa: BLE001 - telemetry hook must not fail warm-up
                pass
        return {"ok": True, "connection_reused": reused, "connect_ms": connect_ms,
                "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2)}

    async def _hbase(self, kind, *keys, slot: int | None = None) -> PortQueryResult:
        if any(not key or "|" in key or len(key) > 100 for key in keys):
            raise ValueError("无效的 HBase 点查条件")
        if slot is not None and (type(slot) is not int or not 1 <= slot <= 96):
            raise ValueError("无效的 HBase 时段")
        started = time.perf_counter()
        settings = self.settings

        def read():
            # Reuse one Thrift connection per AgentPorts instance; serialize use
            # because HappyBase clients are not thread-safe. Reset after a fault.
            with self._hbase_lock:
                repo, connect_ms, reused = self._open_hbase_repo_locked()
                read_started = time.perf_counter()
                try:
                    if kind == "grid_latest":
                        raw = repo.get_grid_latest(*keys)
                    elif kind == "street_daily":
                        raw = repo.get_street_daily(*keys)
                    elif kind == "grid_15min":
                        raw = repo.scan_grid_15min(keys[0], keys[1], slot=slot)
                    elif kind == "city_daily":
                        raw = repo.get_city_daily(*keys)
                    elif kind == "district_daily":
                        raw = repo.get_district_daily(*keys)
                    elif kind == "city_15min":
                        raw = repo.scan_city_15min(keys[0], slot=slot)
                    elif kind == "district_15min":
                        raw = repo.scan_district_15min(keys[0], keys[1], slot=slot)
                    elif slot is None:
                        raw = repo.scan_street_15min(*keys)
                    else:
                        raw = repo.scan_street_15min(*keys, slot=slot)
                except Exception:
                    try:
                        repo.close()
                    finally:
                        self._hbase_repo = None
                    raise
                read_ms = round((time.perf_counter() - read_started) * 1000.0, 2)
                return raw, connect_ms, read_ms, reused

        try:
            async with self._get_semaphore():
                raw, connect_ms, read_ms, reused = await asyncio.wait_for(asyncio.to_thread(read), 10)
            rows = []
            if kind == "grid_15min":
                gid, day = keys
                for row in raw:
                    if (str(row.get("grid_id") or "") != gid or str(row.get("date") or "")[:10] != day
                            or row.get("rowkey") != f"{gid}|{day}|{int(row.get('slot') or 0):02d}"
                            or slot is not None and int(row.get("slot") or 0) != int(slot)):
                        raise DataSourceUnavailableError("HBase 行键与网格数据不一致")
                    rows.append(row)
                rows.sort(key=lambda r: int(r.get("slot") or 0))
            else:
                for values in raw:
                    row = {k: (None if v == "" else v) for k, v in values.items()}
                    key = "|".join(keys)
                    if kind in ("street_15min", "district_15min", "city_15min"):
                        key += f"|{int(row['slot']):02d}"
                        for field, name in (("charge_load", "charge_load_kw"), ("station_load", "station_load_kw"),
                                            ("pv_gen", "pv_gen_kw"), ("num_vehicle", "veh_count"),
                                            ("num_charging", "charging_veh_count"), ("pile_cnt", "pile_count")):
                            if field in row:
                                row[name] = row.pop(field)
                    if kind == "grid_latest":
                        # The legacy d:charge_load column is 96 * daily mean. It is not instantaneous power.
                        for legacy in ("charge_load", "xzq_name", "jd_name", "pile_cnt", "veh", "chg"):
                            row.pop(legacy, None)
                    valid = row.get("rowkey") == key and bool(row.get("date"))
                    if valid and kind in ("street_daily", "street_15min"):
                        valid = tuple(row.get(k) for k in ("district", "street", "date")) == keys
                    elif valid and kind in ("district_daily", "district_15min"):
                        valid = tuple(row.get(k) for k in ("district", "date")) == keys
                    elif valid and kind in ("city_daily", "city_15min"):
                        valid = str(row.get("date")) == keys[0]
                    if (not valid or (slot is not None and kind.endswith("_15min")
                                      and int(row.get("slot") or 0) != int(slot))):
                        raise DataSourceUnavailableError("HBase 行键与业务字段不一致")
                    rows.append(row)
        except (TimeoutError, socket.timeout) as exc:
            raise DataSourceTimeoutError("HBase 点查超时") from exc
        except DataSourceUnavailableError:
            self._reset_hbase_repo()
            raise
        except Exception as exc:
            self._reset_hbase_repo()
            ename = type(exc).__name__
            if isinstance(exc, OSError) or "TTransport" in ename or "Connection" in ename:
                raise HBaseUnreachableError(f"HBase 不可达（{ename}）") from exc
            raise DataSourceUnavailableError(f"HBase 点查失败（{ename}）") from exc
        source = f"HBase {settings.hbase_namespace}:{kind}"
        return PortQueryResult(rows=_normalize_rows(rows), source=source,
                               data_time=rows[0]["date"] if rows else None, mode="real",
                               elapsed_ms=round((time.perf_counter() - started) * 1000.0, 2),
                               read_ms=read_ms, connect_ms=connect_ms, connection_reused=reused)

    async def grid_get(self, grid_id: str) -> PortQueryResult:
        if self.settings.hbase_enabled:
            return await self._hbase("grid_latest", grid_id)
        raise HBaseDisabled("HBase 未启用。")

    async def street_scan(
        self,
        district: str,
        street: str,
        date: str,
        *,
        daily: bool = False,
        slot: int | None = None,
    ) -> PortQueryResult:
        if slot is not None and (daily or type(slot) is not int or not 1 <= slot <= 96):
            raise ValueError("无效的 HBase 街道时段")
        if self.settings.hbase_enabled:
            return await self._hbase("street_daily" if daily else "street_15min", district, street, date,
                                     slot=slot)
        raise HBaseDisabled("HBase 未启用。")

    async def grid_scan(self, grid_id: str, date: str, *, slot: int | None = None) -> PortQueryResult:
        gid, day = str(grid_id or ""), str(date or "")
        if not gid or "|" in gid or len(gid) > 100:
            raise ValueError("无效的 HBase 网格编号")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            raise ValueError("无效的 HBase 网格日期")
        if slot is not None and (not isinstance(slot, int) or isinstance(slot, bool) or not 1 <= slot <= 96):
            raise ValueError("无效的 HBase 网格时段")
        if not self.settings.hbase_enabled:
            raise HBaseDisabled("HBase 未启用。")
        try:
            return await self._hbase("grid_15min", gid, day, slot=slot)
        except DataSourceUnavailableError as exc:
            if "HBase 点查失败" in str(exc):
                raise DataSourceUnavailableError(str(exc).replace("HBase 点查失败", "HBase 网格点查失败")) from exc
            raise

    async def city_scan(self, date: str, *, daily: bool = False,
                        slot: int | None = None) -> PortQueryResult:
        day = str(date or "")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            raise ValueError("无效的 HBase 城市日期")
        if slot is not None and (daily or not isinstance(slot, int) or isinstance(slot, bool)
                                 or not 1 <= slot <= 96):
            raise ValueError("无效的 HBase 城市时段")
        if not self.settings.hbase_enabled:
            raise HBaseDisabled("HBase 未启用。")
        return await self._hbase("city_daily" if daily else "city_15min", day, slot=slot)

    async def district_scan(self, district: str, date: str, *, daily: bool = False,
                            slot: int | None = None) -> PortQueryResult:
        name, day = str(district or ""), str(date or "")
        if not name or "|" in name or len(name) > 100:
            raise ValueError("无效的 HBase 行政区")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            raise ValueError("无效的 HBase 行政区日期")
        if slot is not None and (daily or not isinstance(slot, int) or isinstance(slot, bool)
                                 or not 1 <= slot <= 96):
            raise ValueError("无效的 HBase 行政区时段")
        if not self.settings.hbase_enabled:
            raise HBaseDisabled("HBase 未启用。")
        return await self._hbase("district_daily" if daily else "district_15min", name, day, slot=slot)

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

        # This constant is service-owned metadata. Never expose rt_stream_state
        # to model SQL or extend the user-query table whitelist.
        deadline = time.monotonic() + sql_timeout("mysql", self.settings, 10)
        async def read_cursor():
            try:
                signals, elapsed = await self._sql_worker(
                    deadline, lambda left: self._execute_ro_sync(STATE_SQL, (), timeout_s=left), None)
            except TimeoutError as exc:
                raise DataSourceTimeoutError("读取实时运行状态超时") from exc
            return StreamCursor.read(signals), elapsed

        cursor, meta_ms = await read_cursor()
        async def read_current(sql, params, limit):
            rows, elapsed, _ = await self._run_guarded_sql(
                sql, params, limit=limit, timeout_s=max(0.01, deadline - time.monotonic()))
            if cursor.run_id:
                after, guard_ms = await read_cursor()
                if after.run_id != cursor.run_id:
                    raise DataSourceUnavailableError("回放在查询期间已重启，未返回上一轮数据。")
                elapsed += guard_ms
            return rows, elapsed

        selected = cursor.select(flt.get("date"), flt.get("slot"))
        now = datetime.now(SHANGHAI_TZ).replace(tzinfo=None)
        conn = cursor.connection(now, self.settings.realtime_stale_threshold_sec, selected)
        stamp = dict(stream_state=conn["state"], run_id=conn["run_id"], live_state=conn["live_state"],
                     finalization=conn["finalization"])
        if cursor.run_id and not selected:
            return PortQueryResult(rows=[], source="cpw_app.rt_alert" if kind == "alerts" else "cpw_app.rt_grid_15min",
                                   data_time=None, mode="replay", elapsed_ms=meta_ms, **stamp)
        if kind == "alerts":
            clauses: list[str] = []
            params: dict[str, Any] = {}
            if cursor.run_id:
                clauses.append("a.window_start = :active_window")
                params["active_window"] = selected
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
            if flt.get("slot") is not None:
                clauses.append(f"1 + FLOOR((HOUR(a.window_start) * 60 + MINUTE(a.window_start)) / 15) = :p{idx}")
                params[f"p{idx}"] = int(flt["slot"])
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
            rows, elapsed_ms = await read_current(sql, params, lim)
            for row in rows:
                row.update(stamp, stale=conn["state"] == "stale")
            data_time = str(rows[0]["window_start"]) if rows and rows[0].get("window_start") else None
            return PortQueryResult(
                rows=rows,
                source="cpw_app.rt_alert",
                data_time=data_time,
                mode="replay",
                elapsed_ms=elapsed_ms + meta_ms,
                **stamp,
            )

        # rt_grid_15min holds finalized windows only. Never read the provisional partial table here.
        clauses = []
        params = {}
        if cursor.run_id:
            windows = sorted(cursor.final)[-96:] if kind == "timeseries" else [selected]
            active = {f"active_{i}": value for i, value in enumerate(windows)}
            clauses.append("rt.window_start IN (" + ", ".join(":" + k for k in active) + ")")
            params.update(active)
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
        order_dir = "DESC"
        lim = 96 if kind == "timeseries" else 1
        sql = (
            "SELECT "
            "DATE(rt.window_start) AS date, "
            "1 + FLOOR((HOUR(rt.window_start) * 60 + MINUTE(rt.window_start)) / 15) AS slot, "
            "rt.window_start, rt.window_end, "
            "SUM(CASE WHEN rt.missing_power = 0 THEN rt.charge_load_kw END) AS charge_load_kw, "
            "SUM(CASE WHEN rt.missing_power = 0 AND rt.charge_load_kw IS NOT NULL THEN 1 ELSE 0 END) AS observed_count, "
            "SUM(CASE WHEN rt.missing_vehicle = 0 THEN rt.veh_count END) AS veh_count, "
            "SUM(CASE WHEN rt.missing_vehicle = 0 THEN rt.charging_veh_count END) AS charging_veh_count, "
            "COUNT(CASE WHEN rt.missing_vehicle = 0 THEN rt.veh_count END) AS observed_vehicle_count, "
            "COUNT(CASE WHEN rt.missing_vehicle = 0 THEN rt.charging_veh_count END) AS observed_charging_count, "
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
        rows, elapsed_ms = await read_current(sql, params, lim)
        if kind == "timeseries":
            rows.reverse()
        for row in rows:
            if row.get("slot") is not None:
                row["slot"] = int(row["slot"])
            if kind == "completed":
                row.update({k: flt[k] for k in ("district", "street", "grid_id") if flt.get(k)})
                row.update(completed=True, unit="kW", missing_count=row.get("missing_power_count"))
                for k in ("window_start", "window_end", "updated_at"):
                    if row.get(k):
                        dt = datetime.fromisoformat(str(row[k]))
                        row[k] = (dt if dt.tzinfo else dt.replace(tzinfo=SHANGHAI_TZ)).isoformat()
            row.update(stamp, stale=conn["state"] == "stale")
        data_time = str(rows[-1]["window_start"]) if rows and rows[-1].get("window_start") else None
        return PortQueryResult(
            rows=rows,
            source="cpw_app.rt_grid_15min",
            data_time=data_time,
            mode="replay",
            elapsed_ms=elapsed_ms + meta_ms,
            **stamp,
        )

    @staticmethod
    def _published_cells(flt):
        """Use the P4 experiment's published columns and current enabled rules."""
        from app.services.forecast.service import DATE, ROLLING, ForecastQuery

        day = flt["date"]
        start, length = int(flt["from_slot"]), int(flt["horizon"])
        if day != DATE or not 1 <= start <= 96 or not 1 <= length <= 4 or start + length > 97:
            return []
        scope = {k: flt[k] for k in ("district", "street", "grid_id") if flt.get(k)}
        experiment = flt.get("experiment", "rolling")
        with ForecastQuery(experiment=experiment) as query:
            # publish.rows stores the one-step issue time for each slot. P4 cells derives
            # the other steps from that rolling origin, so check the stored time independently.
            summary = query.db.fetch_one(
                "SELECT COUNT(DISTINCT slot) AS slots, MAX(placeholder) AS placeholder, "
                "SUM(CASE WHEN horizon = 1 AND TIMESTAMPDIFF(SECOND, data_date, issued_at) "
                "= (CAST(slot AS SIGNED) - 2) * 900 THEN 0 ELSE 1 END) AS invalid_issuance, "
                "COUNT(DISTINCT model_name) AS models, MIN(model_name) AS model "
                "FROM ads_forecast WHERE data_date=%s AND slot BETWEEN %s AND %s",
                (day, start, start + length - 1))
            if not summary or not summary["slots"]:
                return []
            if summary["invalid_issuance"]:
                raise DataSourceUnavailableError("预测发布表的起算时间或步长与目标时段不一致")
            # One physical row carries both experiments. Its model_name and issued_at
            # describe the rolling columns, while blind_kw/blind_cars are day-ahead.
            storage_model = ROLLING if experiment == "blind" else query.model
            if (summary["slots"] != length or summary["placeholder"] or summary["models"] != 1 or
                    summary["model"] != storage_model or query.metrics.get("placeholder") or not query.metrics.get("batch_id")):
                raise DataSourceUnavailableError("预测批次不完整、混入占位值或与已发布模型不一致")
            batch = query.metrics["batch_id"]
            rows = []
            for step in range(1, length + 1):
                for cell in query.cells(day, start + step - 1, step):
                    if any(cell.get(key) != value for key, value in scope.items()):
                        continue
                    rows.append(dict(cell, batch_id=batch, experiment=experiment))
                    if len(rows) > 500:
                        return rows
            # Reject a batch switch between threshold, profile and prediction reads.
            after = query.db.fetch_one(
                "SELECT batch_id FROM ads_forecast_metrics WHERE date=%s AND model_name=%s AND placeholder=0",
                (day, query.model))
            if not after or after["batch_id"] != batch:
                raise DataSourceUnavailableError("预测批次发生变化，请重新查询")
            return rows

    async def forecast_read(
        self,
        kind: ForecastReadKind,
        filters: dict[str, Any] | None = None,
    ) -> PortQueryResult:
        """Use the same point-in-time predictions and risk rules as the forecast page."""
        flt = dict(filters or {})
        if flt.get("experiment", "rolling") not in ("rolling", "blind"):
            raise ValueError("未知预测实验。")
        target_date = str(flt.get("date") or "2026-09-07")
        flt["date"] = target_date
        started = time.perf_counter()

        if kind == "published":
            try:
                async with self._get_semaphore():
                    rows = await asyncio.wait_for(asyncio.to_thread(self._published_cells, flt), 10)
            except TimeoutError as exc:
                raise DataSourceTimeoutError("读取已发布预测超时") from exc
            except DataSourceUnavailableError:
                raise
            except Exception as exc:
                raise DataSourceUnavailableError("无法读取已发布的预测批次或预警规则") from exc
            return PortQueryResult(rows=_normalize_rows(rows[:500]), mode="real", source="cpw_app.ads_forecast",
                                   data_time=target_date, truncated=len(rows) > 500,
                                   elapsed_ms=round((time.perf_counter() - started) * 1000, 2))

        if kind in ("grid", "heatmap", "alerts"):
            start = int(flt.get("from_slot") or flt.get("slot") or flt.get("target_slot") or 73)
            if not 1 <= start <= 96:
                raise ValueError("预测时段必须在 1–96 之间")
            if kind == "alerts":
                flt["from_slot"] = start
                flt["horizon"] = min(97 - start, max(1, min(4, int(flt.get("horizon") or 4))))
                flt.pop("slot", None)
            else:
                flt.update(slot=start, horizon=1)

        # Only fall back when the entire test day lacks a real forecast batch or tables are missing (MySQL 1146).
        # An empty region or zero alarms within a real batch is not missing inference.
        if kind in ("overview", "series", "grid", "heatmap", "alerts") and target_date == "2026-09-07":
            probe_sql = (
                "SELECT date FROM ads_forecast_metrics WHERE date = :p1 AND placeholder = 0 LIMIT 1"
                if kind == "overview"
                else "SELECT grid_id FROM ads_forecast WHERE data_date = :p1 AND placeholder = 0 LIMIT 1"
            )
            try:
                available, _, _ = await self._run_guarded_sql(
                    probe_sql,
                    {"p1": target_date},
                    limit=1,
                )
            except Exception as exc:
                if is_mysql_missing_table_error(exc):
                    return await self._compute_grid_slot_mean_baseline(
                        kind,
                        target_date,
                        flt,
                        missing_table_fallback=True,
                    )
                raise
            if not available:
                return await self._compute_grid_slot_mean_baseline(kind, target_date, flt)

        try:
            from app.services.forecast.service import agent_rows

            async with self._get_semaphore():
                rows = await asyncio.wait_for(asyncio.to_thread(agent_rows, kind, flt), timeout=10)
        except ImportError as exc:
            raise DataSourceUnavailableError("预测服务未安装或缺少必要依赖") from exc
        except TimeoutError as exc:
            raise DataSourceTimeoutError("预测数据源查询超时") from exc
        except (pymysql.MySQLError, OSError) as exc:
            if kind != "rules" and is_mysql_missing_table_error(exc):
                return await self._compute_grid_slot_mean_baseline(
                    kind,
                    target_date,
                    flt,
                    missing_table_fallback=True,
                )
            if exc.args and exc.args[0] in _MYSQL_TIMEOUT_ERRNOS:
                raise DataSourceTimeoutError("预测数据源查询超时") from exc
            raise DataSourceUnavailableError("预测数据源不可用，请检查服务表和只读连接") from exc

        source = {
            "rules": "cpw_app.forecast_rules",
            "overview": "cpw_app.ads_forecast_metrics",
            "series": "cpw_app.ads_forecast_series",
        }.get(kind, "cpw_app.ads_forecast")
        if kind == "series" and any(flt.get(k) for k in ("grid_id", "street", "district")):
            source = "cpw_app.ads_forecast"
        return PortQueryResult(
            rows=_normalize_rows(rows),
            source=source,
            data_time=None if kind == "rules" or not rows else target_date,
            mode="placeholder" if any(r.get("placeholder") for r in rows) else "real",
            elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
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
        if target_date <= baseline_end:
            raise ValueError("同段均值基线的训练日期必须早于预测日期")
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
                "SELECT sub.slot, SUM(sub.slot_load_kw) AS predicted_kw "
                "FROM ("
                "  SELECT p.grid_id, p.slot, AVG(p.charge_load_kw) AS slot_load_kw "
                "  FROM dws_panel AS p "
                "  JOIN dim_grid AS g ON p.grid_id = g.grid_id "
                f"  WHERE {' AND '.join(clauses)} "
                "  GROUP BY p.grid_id, p.slot"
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

        # Heatmap / grid / alerts use the same historical training dates joined with dim_grid + dim_pile_info.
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
    "SqlExecutionError",
    "_bind_sql_params",
]
