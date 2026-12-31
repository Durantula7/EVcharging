"""Unit tests for HiveServer2/Tez session reuse (no live cluster required)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, PropertyMock, patch

import pytest
from pyhive.hive import ttypes
from thrift.transport.TTransport import TTransportException

from app.agents.hive.mysql_ro import AgentPorts
from app.agents.hive.warehouse import (
    HiveSessionPool,
    close_all_hive_pools,
    hive_sql,
    read_hive,
)
from app.agents.settings import AgentSettings


class FakeCursor:
    def __init__(self, connection):
        self.connection = connection
        self.description = connection.description
        self.cancelled = False
        self.closed = False

    def execute(self, sql, params=None, async_=False):
        if self.connection.execute_error is not None:
            raise self.connection.execute_error
        self.connection.executions += 1

    def poll(self, get_progress_update=False):
        return SimpleNamespace(operationState=self.connection.state)

    def fetchmany(self, size):
        return list(self.connection.rows)[:size]

    def cancel(self):
        self.cancelled = True

    def close(self):
        self.closed = True


class FakeConnection:
    def __init__(
        self,
        *,
        state=None,
        execute_error: Exception | None = None,
        description=None,
        rows=None,
    ):
        self.state = state or ttypes.TOperationState.FINISHED_STATE
        self.execute_error = execute_error
        self.description = description or [("n",)]
        self.rows = rows or [(28110,)]
        self.executions = 0
        self.closed = False
        self.cursors: list[FakeCursor] = []

    def cursor(self):
        cursor = FakeCursor(self)
        self.cursors.append(cursor)
        return cursor

    def close(self):
        self.closed = True


def _settings(**overrides) -> AgentSettings:
    options = {
        "hive_enabled": True,
        "hive_ro_user": "cpw_ro",
        "hive_session_pool_size": 1,
        **overrides,
    }
    return AgentSettings(**options)


def test_pool_reuses_connection_across_queries_and_closes_on_shutdown():
    settings = _settings()
    pool = HiveSessionPool(settings)
    connection = FakeConnection()
    try:
        with patch("app.agents.hive.warehouse._connect", return_value=connection) as connect:
            first = read_hive(settings, "SELECT COUNT(*) AS n FROM cpw_app.dim_grid", {}, 10, 10, pool)
            second = read_hive(settings, "SELECT COUNT(*) AS n FROM cpw_app.dim_grid", {}, 10, 10, pool)
        assert first[0] == second[0] == [{"n": 28110}]
        connect.assert_called_once()
        assert connection.executions == 2
        assert connection.closed is False
        assert len(connection.cursors) == 2
        assert all(cursor.closed for cursor in connection.cursors)

        close_all_hive_pools()
        assert connection.closed is True
    finally:
        pool.close()


def test_pool_retries_once_on_stale_reused_connection():
    settings = _settings()
    pool = HiveSessionPool(settings)
    stale = FakeConnection(execute_error=ConnectionResetError("connection reset"))
    fresh = FakeConnection()
    try:
        pool.release(stale)
        with patch("app.agents.hive.warehouse._connect", side_effect=[fresh]) as connect:
            result = read_hive(settings, "SELECT COUNT(*) AS n FROM cpw_app.dim_grid", {}, 10, 10, pool)
        assert result[0] == [{"n": 28110}]
        connect.assert_called_once()
        assert stale.closed is True
        assert fresh.closed is False
        assert fresh.executions == 1
    finally:
        pool.close()


def test_transport_timeout_on_pooled_session_never_replays():
    settings = _settings()
    pool = HiveSessionPool(settings)
    stale = FakeConnection(execute_error=TTransportException(type=TTransportException.TIMED_OUT))
    pool.release(stale)
    with patch("app.agents.hive.warehouse._connect") as connect, pytest.raises(TimeoutError):
        read_hive(settings, "SELECT COUNT(*) FROM dim_grid", {}, 10, 1, pool)
    connect.assert_not_called()
    assert stale.closed and stale.cursors[0].cancelled


@pytest.mark.parametrize("late", ["connect", "execute", "poll", "metadata", "fetch", None])
def test_worker_checks_one_deadline_between_hive_calls(late):
    settings = _settings()
    pool = HiveSessionPool(settings)
    clock = 0
    calls = []
    connection = MagicMock()
    cursor = connection.cursor.return_value

    def step(name, result=None):
        nonlocal clock
        calls.append(name)
        clock += 10 if late == name else 1
        return result

    cursor.execute.side_effect = lambda *a, **kw: step("execute")
    finished = SimpleNamespace(operationState=ttypes.TOperationState.FINISHED_STATE)
    cursor.poll.side_effect = lambda **kw: step("poll", finished)
    type(cursor).description = PropertyMock(side_effect=lambda: step("metadata", [("n",)]))
    cursor.fetchmany.side_effect = lambda size: step("fetch", [(28110,)])
    with (patch("app.agents.hive.warehouse.time", SimpleNamespace(monotonic=lambda: clock)),
          patch("app.agents.hive.warehouse._connect", side_effect=lambda *a: step("connect", connection))):
        if late:
            with pytest.raises(TimeoutError):
                read_hive(settings, "SELECT COUNT(*) FROM dim_grid", {}, 10, 1, pool)
            assert calls[-1] == late
            assert cursor.cancel.called == (late != "connect")
            connection.close.assert_called_once()
        else:
            rows, _ = read_hive(settings, "SELECT COUNT(*) FROM dim_grid", {}, 10, 1, pool)
            assert rows == [{"n": 28110}]
            assert [c.args[0] for c in connection._hive_socket.setTimeout.call_args_list] == [
                9000, 8000, 7000, 6000, 5000,
            ]
            connection.close.assert_not_called()
    pool.close()


def test_timeout_discards_connection_and_next_query_reconnects():
    settings = _settings()
    pool = HiveSessionPool(settings)
    timed_out = FakeConnection(state=ttypes.TOperationState.TIMEDOUT_STATE)
    healthy = FakeConnection()
    try:
        with patch("app.agents.hive.warehouse._connect", side_effect=[timed_out, healthy]) as connect:
            with pytest.raises(TimeoutError):
                read_hive(settings, "SELECT COUNT(*) AS n FROM cpw_app.dim_grid", {}, 10, 10, pool)
            assert timed_out.closed is True
            assert timed_out.cursors[0].cancelled is True
            result = read_hive(settings, "SELECT COUNT(*) AS n FROM cpw_app.dim_grid", {}, 10, 10, pool)
        assert result[0] == [{"n": 28110}]
        assert connect.call_count == 2
        assert healthy.closed is False
    finally:
        pool.close()


def test_disabled_pool_opens_and_closes_per_query():
    settings = _settings(hive_session_pool_size=0)
    pool = HiveSessionPool(settings)
    first = FakeConnection()
    second = FakeConnection()
    try:
        with patch("app.agents.hive.warehouse._connect", side_effect=[first, second]) as connect:
            read_hive(settings, "SELECT COUNT(*) AS n FROM cpw_app.dim_grid", {}, 10, 10, pool)
            read_hive(settings, "SELECT COUNT(*) AS n FROM cpw_app.dim_grid", {}, 10, 10, pool)
        assert connect.call_count == 2
        assert first.closed and second.closed
    finally:
        pool.close()


def test_agent_ports_reuses_hive_session_and_shutdown_closes_it():
    settings = _settings()
    ports = AgentPorts(settings)
    connection = FakeConnection()
    try:
        with patch("app.agents.hive.warehouse._connect", return_value=connection) as connect:
            first = asyncio.run(ports.select(
                "hive", "SELECT COUNT(*) AS n FROM cpw_app.dim_grid", timeout_s=10, limit=10,
            ))
            second = asyncio.run(ports.select(
                "hive", "SELECT COUNT(*) AS n FROM cpw_app.dim_grid", timeout_s=10, limit=10,
            ))
        assert first["rows"] == second["rows"] == [{"n": 28110}]
        assert first["engine"] == second["engine"] == "hive"
        connect.assert_called_once()
        assert connection.executions == 2
        close_all_hive_pools()
        assert connection.closed is True
    finally:
        ports._hive_pool.close()


def test_hive_sql_adds_dt_partition_pruning_predicates_for_dws_panel():
    sql = (
        "SELECT p.`date`, p.slot, SUM(p.charge_load_kw) AS kw FROM dws_panel AS p "
        "WHERE p.`date` BETWEEN :start_date AND :end_date AND p.slot = :slot "
        "GROUP BY p.`date`, p.slot LIMIT 500"
    )
    rendered = hive_sql(sql, {"start_date": "2026-09-02", "end_date": "2026-09-07", "slot": 73}, 500)
    assert "`p`.`date` BETWEEN :start_date AND :end_date" in rendered
    assert "`p`.`dt` BETWEEN '20260902' AND '20260907'" in rendered
    assert rendered.count("`p`.`dt`") == 1

    eq = hive_sql("SELECT SUM(charge_load_kw) AS x FROM dws_panel WHERE `date` = :d LIMIT 1",
                  {"d": "2026-09-07"}, 1)
    assert "`dt` = '20260907'" in eq
    literal = hive_sql("SELECT SUM(charge_load_kw) AS x FROM dws_panel WHERE `date` = '2026-09-07' LIMIT 1", {}, 1)
    assert "`dt` = '20260907'" in literal
    unrelated = hive_sql("SELECT COUNT(*) AS n FROM ads_kpi WHERE `date` = '2026-09-07' LIMIT 1", {}, 1)
    assert "`dt`" not in unrelated
