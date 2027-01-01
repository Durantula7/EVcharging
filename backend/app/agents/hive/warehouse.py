"""HiveServer2 read path for the cpw_app views provisioned by 07_cpw_app_views.sql."""
from __future__ import annotations

import math
import re
import threading
import time
import weakref
from collections.abc import Mapping
from contextlib import suppress
from datetime import date

import sqlglot
from sqlglot import exp

from app.agents.guard import validate_sql_ast


def _hive_partition_date(node, params):
    raw = None
    if isinstance(node, exp.Placeholder) and isinstance(params, Mapping):
        raw = params.get(node.this)
    elif isinstance(node, exp.Literal) and node.is_string:
        raw = node.this
    if raw is None:
        return None
    text = str(raw)[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return None
    try:
        date.fromisoformat(text)
    except ValueError:
        return None
    return text.replace("-", "")


def _nearest_select(node):
    parent = node.parent
    while parent is not None and not isinstance(parent, exp.Select):
        parent = parent.parent
    return parent


def _add_hive_partition_filters(root, params):
    """Translate cpw_app.dws_panel.date predicates into pruning predicates on dt.

    cpw_app.dws_panel derives `date` from the partition column `dt`, so Hive
    cannot prune partitions for `date = ...` / `date BETWEEN ...` alone.
    Derived tables and scalar subqueries are handled independently as well.
    """
    if not isinstance(root, exp.Select) or not isinstance(params, Mapping):
        return
    selects = [root, *(node for node in root.find_all(exp.Select) if node is not root)]
    for select in selects:
        aliases = set()
        for table in select.find_all(exp.Table):
            if (table.name.lower() == "dws_panel"
                    and _nearest_select(table) is select):
                aliases.add((table.alias_or_name or "").lower())
        if not aliases:
            continue
        where = select.args.get("where")
        if not where:
            continue

        def belongs(column, aliases_set):
            if (not isinstance(column, exp.Column) or column.name.lower() != "date"
                    or _nearest_select(column) is not select):
                return False
            table = (column.table or "").lower()
            if table:
                return table in aliases_set
            return len(aliases_set) == 1 and "" in aliases_set or len(aliases_set) == 1

        def dt_column(column):
            return exp.Column(this=exp.to_identifier("dt"), table=exp.to_identifier(column.table) if column.table else None)

        if any(isinstance(c, exp.Column) and c.name.lower() == "dt"
               and _nearest_select(c) is select
               and ((c.table or "").lower() in aliases or not c.table)
               for c in where.find_all(exp.Column)):
            continue
        extras = []
        for node in where.find_all(exp.Between):
            col = node.this
            if not isinstance(col, exp.Column) or not belongs(col, aliases):
                continue
            low = _hive_partition_date(node.args.get("low"), params)
            high = _hive_partition_date(node.args.get("high"), params)
            if low and high:
                extras.append(exp.Between(this=dt_column(col), low=exp.Literal.string(low), high=exp.Literal.string(high)))
        for node in where.find_all(exp.EQ):
            col, value = node.this, node.expression
            if not isinstance(col, exp.Column) or not belongs(col, aliases):
                continue
            converted = _hive_partition_date(value, params)
            if converted:
                extras.append(exp.EQ(this=dt_column(col), expression=exp.Literal.string(converted)))
        for node in where.find_all(exp.In):
            col = node.this
            if not isinstance(col, exp.Column) or not belongs(col, aliases):
                continue
            converted = [_hive_partition_date(value, params) for value in node.expressions]
            if converted and all(converted):
                extras.append(exp.In(this=dt_column(col), expressions=[exp.Literal.string(v) for v in converted]))
        for op_name in ("GTE", "GT", "LTE", "LT"):
            op = getattr(exp, op_name, None)
            if op is None:
                continue
            for node in where.find_all(op):
                col, value = node.this, node.expression
                if not isinstance(col, exp.Column) or not belongs(col, aliases):
                    continue
                converted = _hive_partition_date(value, params)
                if converted:
                    extras.append(op(this=dt_column(col), expression=exp.Literal.string(converted)))
        if extras:
            for predicate in extras:
                select.where(predicate, copy=False)


def hive_sql(sql, params, limit):
    """Guard both the source expression and the rendered Hive dialect before binding values."""
    checked = validate_sql_ast(sql, max_limit=limit)
    if not checked.allowed:
        raise PermissionError(checked.reason)
    root = sqlglot.parse_one(checked.rewritten_sql, read="mysql")
    # Quoting all identifiers preserves the reserved date alias on the course views.
    rendered = root.sql(dialect="hive", identify=True, unsupported_level=sqlglot.ErrorLevel.RAISE)
    parsed = sqlglot.parse_one(rendered, read="hive")
    checked_hive = validate_sql_ast(parsed.sql(dialect="mysql"), max_limit=limit)
    if not checked_hive.allowed:
        raise PermissionError(checked_hive.reason)
    names = {p.name for p in parsed.find_all(exp.Placeholder)}
    if isinstance(params, Mapping) and names != set(params):
        raise ValueError("Hive 参数与占位符不匹配")
    if any(tbl.name.lower().startswith("rt_") or tbl.name.lower().startswith("ads_forecast")
           for tbl in parsed.find_all(exp.Table)):
        raise ValueError("Hive 离线视图未提供实时或预测服务表")
    # dt is a trusted internal partition column (not exposed in the model SQL
    # whitelist). Add pruning predicates only after the user SQL passed both
    # the MySQL and Hive guard checks.
    _add_hive_partition_filters(root, params)
    return root.sql(dialect="hive", identify=True, unsupported_level=sqlglot.ErrorLevel.RAISE)


def _connect(settings, timeout_s):
    from pyhive import hive
    from thrift.transport import TSocket, TTransport

    if not settings.hive_ro_user or settings.hive_ro_user.casefold() in ("root", "admin", "hive", "anonymous"):
        raise PermissionError("P2 需配置独立只读 Hive 用户")
    connect_timeout = min(
        float(timeout_s),
        float(getattr(settings, "hive_connect_timeout_sec", 5) or 5),
    )
    sock = TSocket.TSocket(settings.hive_host, settings.hive_port)
    sock.setTimeout(max(1, int(connect_timeout * 1000)))
    transport = TTransport.TBufferedTransport(sock)
    if settings.hive_auth != "NOSASL":
        import thrift_sasl
        if settings.hive_auth in ("LDAP", "CUSTOM") and not settings.hive_ro_password:
            raise PermissionError("未配置 Hive 只读身份凭证")
        transport = thrift_sasl.TSaslClientTransport(
            lambda: hive.get_installed_sasl(host=settings.hive_host, sasl_auth="PLAIN",
                                            username=settings.hive_ro_user,
                                            password=settings.hive_ro_password or "x"), "PLAIN", sock)
    try:
        # Keep the server-side session query timeout at the configured maximum; each caller's
        # actual remaining budget is still enforced by the client poll loop and socket timeout.
        session_timeout = max(
            1,
            math.ceil(max(float(timeout_s), float(getattr(settings, "hive_query_timeout_sec", 30) or 30))),
        )
        conn = hive.Connection(thrift_transport=transport, username=settings.hive_ro_user, database="cpw_app",
                               configuration={"hive.query.timeout.seconds": str(session_timeout),
                                              "hive.resultset.use.unique.column.names": "false"})
        conn._hive_socket = sock
        return conn
    except Exception:
        transport.close()
        raise


class HiveSessionPool:
    """Small per-orchestrator pool of persistent HiveServer2/Tez sessions.

    Each PyHive connection keeps its HiveServer2 session (and therefore its Tez session/AM)
    alive between queries. Connections are never shared concurrently: one lease is checked
    out per query and returned only after a successful result fetch.
    """

    def __init__(self, settings) -> None:
        self.settings = settings
        self.max_size = max(0, min(4, int(getattr(settings, "hive_session_pool_size", 1) or 0)))
        self.idle_ttl_sec = max(0, int(getattr(settings, "hive_session_idle_sec", 600) or 0))
        self._lock = threading.Lock()
        self._idle: list[tuple[object, float]] = []
        with _POOLS_LOCK:
            _POOLS.add(self)

    def acquire(self, timeout_s: float):
        deadline = time.monotonic() + timeout_s
        while True:
            with self._lock:
                if not self._idle:
                    break
                connection, released_at = self._idle.pop()
            if self.idle_ttl_sec <= 0 or time.monotonic() - released_at > self.idle_ttl_sec:
                _close_quietly(connection)
                continue
            return connection, True
        return _connect(self.settings, _remaining(deadline)), False

    def release(self, connection) -> None:
        if connection is None or self.max_size <= 0 or self.idle_ttl_sec <= 0:
            _close_quietly(connection)
            return
        with self._lock:
            if len(self._idle) < self.max_size:
                self._idle.append((connection, time.monotonic()))
                return
        _close_quietly(connection)

    def close(self) -> None:
        with self._lock:
            connections = [conn for conn, _ in self._idle]
            self._idle.clear()
        for conn in connections:
            _close_quietly(conn)


_POOLS: "weakref.WeakSet[HiveSessionPool]" = weakref.WeakSet()
_POOLS_LOCK = threading.Lock()


def close_all_hive_pools() -> None:
    """Close idle pooled Hive sessions (called on FastAPI shutdown)."""
    with _POOLS_LOCK:
        pools = list(_POOLS)
    for pool in pools:
        with suppress(Exception):
            pool.close()


def _close_quietly(connection) -> None:
    if connection is not None:
        with suppress(Exception):
            connection.close()


def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError
    return left


def _set_socket_timeout(connection, timeout_s: float) -> None:
    sock = getattr(connection, "_hive_socket", None)
    if sock is not None:
        sock.setTimeout(max(1, int(timeout_s * 1000)))


def _is_stale_session_error(exc: Exception) -> bool:
    """Transport/session loss on a reused connection can be retried once on a fresh one."""
    if isinstance(exc, (TimeoutError, PermissionError, ValueError)):
        return False
    if isinstance(exc, (ConnectionError, EOFError)):
        return True
    names = {cls.__name__.lower() for cls in type(exc).__mro__}
    if names & {"ttransportexception", "brokenpipeerror", "connectionreseterror",
                "connectionrefusederror", "connectionabortederror"}:
        return True
    text = str(exc).lower()
    return any(token in text for token in (
        "invalid session", "session is closed", "session closed", "broken pipe",
        "connection reset", "connection refused", "connection aborted", "transportexception",
        "could not connect",
    ))


def read_hive(settings, sql, bound_params, timeout_s, limit, pool=None):
    from pyhive.hive import ttypes
    from thrift.transport.TTransport import TTransportException

    started = time.monotonic()
    deadline = started + timeout_s
    attempt = 0
    while True:
        remaining = _remaining(deadline)
        if pool is not None:
            connection, reused = pool.acquire(remaining)
        else:
            connection, reused = _connect(settings, remaining), False
        cursor = None
        keep = submitted = False
        try:
            # Acquiring a lease, handshaking and all RPCs share one deadline.
            _remaining(deadline)
            cursor = connection.cursor()
            _set_socket_timeout(connection, _remaining(deadline))
            submitted = True
            cursor.execute(sql, bound_params or None, async_=True)
            codes = ttypes.TOperationState
            while True:
                _set_socket_timeout(connection, _remaining(deadline))
                status = cursor.poll(get_progress_update=False).operationState
                if status == codes.FINISHED_STATE:
                    break
                if status == codes.TIMEDOUT_STATE:
                    raise TimeoutError
                if status not in (codes.INITIALIZED_STATE, codes.RUNNING_STATE, codes.PENDING_STATE):
                    raise RuntimeError("HiveServer2 未能完成查询")
                time.sleep(min(.04, _remaining(deadline)))
            # PyHive fetches metadata lazily when reading cursor.description.
            _set_socket_timeout(connection, _remaining(deadline))
            columns = [d[0].split(".")[-1].lower() for d in cursor.description]
            if len(columns) != len(set(columns)):
                raise ValueError("Hive 查询存在同名结果列，请指定唯一别名")
            _set_socket_timeout(connection, _remaining(deadline))
            rows = [dict(zip(columns, row, strict=True)) for row in cursor.fetchmany(limit + 1)]
            _set_socket_timeout(connection, _remaining(deadline))
            keep = True
            return rows, round((time.monotonic() - started) * 1000, 2)
        except Exception as exc:
            # Thrift wraps socket timeouts. A timeout on a pooled session must
            # not be mistaken for a stale socket and retried on another lease.
            if (isinstance(exc, TimeoutError) or time.monotonic() >= deadline or
                    isinstance(exc, TTransportException) and exc.type == TTransportException.TIMED_OUT):
                with suppress(Exception):
                    _set_socket_timeout(connection, max(.001, deadline - time.monotonic()))
                if submitted:
                    with suppress(Exception):
                        cursor.cancel()
                raise TimeoutError from exc
            if (pool is not None and reused and attempt == 0
                    and _is_stale_session_error(exc) and time.monotonic() < deadline):
                attempt += 1
                continue
            raise
        finally:
            if cursor:
                with suppress(Exception):
                    cursor.close()
            if keep and pool is not None:
                pool.release(connection)
            else:
                _close_quietly(connection)
