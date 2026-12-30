"""HiveServer2 read path for the cpw_app views provisioned by 07_cpw_app_views.sql."""
from __future__ import annotations

import math
import time
from collections.abc import Mapping
from contextlib import suppress

import sqlglot
from sqlglot import exp

from app.agents.guard import validate_sql_ast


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
    return rendered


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
        conn = hive.Connection(thrift_transport=transport, username=settings.hive_ro_user, database="cpw_app",
                               configuration={"hive.query.timeout.seconds": str(max(1, math.ceil(timeout_s))),
                                              "hive.resultset.use.unique.column.names": "false"})
        # After handshake succeeds, widen socket timeout to the query budget so HiveServer2 SQL compilation/poll
        # does not trip the shorter connect timeout.
        sock.setTimeout(max(1, int(timeout_s * 1000)))
        return conn
    except Exception:
        transport.close()
        raise


def read_hive(settings, sql, bound_params, timeout_s, limit):
    from pyhive.hive import ttypes

    started = time.monotonic()
    deadline = started + timeout_s
    connection = _connect(settings, timeout_s)
    cursor = None
    try:
        if time.monotonic() >= deadline:
            raise TimeoutError
        cursor = connection.cursor()
        cursor.execute(sql, bound_params or None, async_=True)
        codes = ttypes.TOperationState
        while True:
            if time.monotonic() >= deadline:
                raise TimeoutError
            status = cursor.poll(get_progress_update=False).operationState
            if status == codes.FINISHED_STATE:
                break
            if status == codes.TIMEDOUT_STATE:
                raise TimeoutError
            if status not in (codes.INITIALIZED_STATE, codes.RUNNING_STATE, codes.PENDING_STATE):
                raise RuntimeError("HiveServer2 未能完成查询")
            time.sleep(max(0, min(.04, deadline - time.monotonic())))
        columns = [d[0].split(".")[-1].lower() for d in cursor.description]
        if len(columns) != len(set(columns)):
            raise ValueError("Hive 查询存在同名结果列，请指定唯一别名")
        if time.monotonic() >= deadline:
            raise TimeoutError
        rows = [dict(zip(columns, row, strict=True)) for row in cursor.fetchmany(limit + 1)]
        if time.monotonic() >= deadline:
            raise TimeoutError
        return rows, round((time.monotonic() - started) * 1000, 2)
    except TimeoutError:
        if cursor:
            with suppress(Exception):
                cursor.cancel()
        raise
    finally:
        if cursor:
            with suppress(Exception):
                cursor.close()
        with suppress(Exception):
            connection.close()
