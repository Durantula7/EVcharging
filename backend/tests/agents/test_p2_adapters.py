"""Adapter contract tests with stub drivers. These provide no live cluster evidence."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest

from app.agents.guard import validate_sql_ast
from app.agents.hive.mysql_ro import AgentPorts, DataSourceUnavailableError, DataSourceTimeoutError
from app.agents.hive.warehouse import hive_sql
from app.agents.local_ports import DAY
from app.agents.query.strategies import build_multi_day_history_sql
from app.agents.settings import AgentSettings
from app.agents.tools import HBaseLookupTool, SqlQueryTool

SCOPE = dict(district="杨浦区", street="长海路街道")


def test_real_hbase_keys_and_grid_aliases_and_no_silent_switch():
    agent = AgentPorts(AgentSettings(hbase_enabled=True))
    tool = HBaseLookupTool(agent)
    with patch("app.agents.hive.mysql_ro.HBaseRepository") as repo:
        r = repo.return_value
        r.scan_street_15min.return_value = [
            dict(**SCOPE, slot=i, date=DAY, rowkey=f"杨浦区|长海路街道|{DAY}|{i:02d}",
                 charge_load=0 if i == 1 else "" if i == 2 else 57) for i in range(1, 97)]
        result = asyncio.run(tool.aexecute(dict(**SCOPE, lookup_type="street_15min", date=DAY, require_hbase=True)))
        assert result["status"] == "ok" and result["source"] == "HBase cpw:street_15min"
        assert result["rows"][0]["charge_load_kw"] == 0 and result["rows"][1]["charge_load_kw"] is None
        assert result["rows"][-1]["rowkey"].endswith("|96")
        r.scan_street_15min.assert_called_once_with("杨浦区", "长海路街道", DAY)
        r.get_grid_latest.return_value = [dict(date=DAY, grid_id="125_120", rowkey="125_120", charge_load=96,
                                              avg_charge_load_kw=1, energy_kwh=24)]
        grid = asyncio.run(agent.grid_get("125_120"))
        assert grid["rows"][0]["avg_charge_load_kw"] == 1 and "charge_load" not in grid["rows"][0]
        r.scan_street_15min.return_value[0]["rowkey"] = "错误键"
        with pytest.raises(DataSourceUnavailableError):
            asyncio.run(agent.street_scan(**SCOPE, date=DAY))
        assert r.close.call_count == 1  # one persistent connection is reused until a fault resets it
        assert repo.call_count == 1
    disabled = AgentPorts(AgentSettings(hbase_enabled=False))
    with patch.object(disabled, "_run_guarded_sql", AsyncMock()) as mysql:
        res = asyncio.run(HBaseLookupTool(disabled).aexecute(dict(**SCOPE, lookup_type="street_15min",
                                                                  date=DAY, require_hbase=True)))
        assert res["status"] == "unavailable"
        mysql.assert_not_awaited()


def test_hive_driver_uses_dialect_bound_values_timeout_and_separate_engine():
    from pyhive.hive import ttypes
    ports = AgentPorts(AgentSettings(hive_enabled=True))
    params, _ = build_multi_day_history_sql(SCOPE, {"date": DAY, "slot": 79}, 5, False)
    params["engine"] = "hive"
    with patch("app.agents.hive.warehouse._connect") as connect, patch.object(ports, "_execute_ro_sync") as mysql:
        cursor = connect.return_value.cursor.return_value
        code = ttypes.TOperationState
        cursor.poll.return_value = SimpleNamespace(operationState=code.FINISHED_STATE)
        cursor.description = [("p.date",), ("p.slot",), ("charge_load_kw",)]
        cursor.fetchmany.return_value = [(DAY, 79, 123.45)]
        out = asyncio.run(SqlQueryTool(ports).aexecute(dict(params, timeout_s=20)))
        assert out["status"] == "ok" and out["source"].startswith("HiveServer2 ")
        assert out["rows"][0]["date"] == DAY and out["rows"][0]["charge_load_kw"] == 123.45
        sql, values = cursor.execute.call_args.args
        assert "长海路街道" not in sql and "%(street)s" in sql and "`date`" in sql
        assert values["street"] == "长海路街道" and values["slot"] == 79
        assert out["sql"].count(":slot") == 1
        connect.assert_called_once()
        assert connect.call_args.args[0] is ports.settings
        assert 10 < connect.call_args.args[1] <= 20
        cursor.poll.return_value = SimpleNamespace(operationState=code.TIMEDOUT_STATE)
        with pytest.raises(DataSourceTimeoutError):
            asyncio.run(ports.select("hive", params["sql"], params["params"]))
        cursor.cancel.assert_called_once()
        mysql.assert_not_called()
    with pytest.raises(ValueError):
        hive_sql(params["sql"], {}, 500)
    with pytest.raises(PermissionError):
        hive_sql("select * from mysql.user", {}, 500)


def test_completed_realtime_excludes_provisional_and_preserves_business_time():
    ports = AgentPorts()
    row = dict(window_start=DAY + " 19:30:00", window_end=DAY + " 19:45:00",
               date=DAY, slot=79, updated_at=DAY + " 19:46:00", charge_load_kw=123,
               observed_count=1, grid_count=2, missing_power_count=1)
    with patch.object(ports, "_execute_ro_sync", return_value=([row], .1)) as execute:
        res = asyncio.run(ports.realtime_read("completed", SCOPE))
        sql, params = execute.call_args.args
        assert validate_sql_ast(sql, 1).allowed and "rt_grid_15min" in sql and "_partial" not in sql
        assert "missing_power" in sql and "observed_count" in sql and "LIMIT 1" in sql
        assert set(params.values()) == set(SCOPE.values())
        assert res["mode"] == "replay" and row["completed"] and row["unit"] == "kW"
        assert row["window_end"] == DAY + "T19:45:00+08:00"
        assert row["missing_count"] == 1 and row["district"] == "杨浦区"


def test_published_forecast_batch_and_horizon_no_baseline():
    agent = AgentPorts()
    with patch("app.services.forecast.service.ForecastQuery") as factory, \
            patch.object(agent, "_compute_grid_slot_mean_baseline", AsyncMock()) as fallback:
        service = factory.return_value.__enter__.return_value
        service.model = "rolling"
        service.metrics = {"batch_id": "batch-1"}
        summary = dict(slots=4, placeholder=0, models=1, model="rolling", invalid_issuance=0)
        service.db.fetch_one.side_effect = [
            summary, {"batch_id": "batch-1"}, {"slots": 0}, summary, {"batch_id": "new"},
            {**summary, "invalid_issuance": 1},
        ]
        service.cells = MagicMock(side_effect=lambda d, s, h: [
            dict(**SCOPE, grid_id="125_120", target_slot=s, horizon=h, capacity_kw=600),
            dict(street="另一街道", district="杨浦区", grid_id="126_121")])
        params = dict(**SCOPE, date=DAY, from_slot=80, horizon=4)
        out = asyncio.run(agent.forecast_read("published", params))
        assert [(r["target_slot"], r["horizon"]) for r in out["rows"]] == [(80, 1), (81, 2), (82, 3), (83, 4)]
        assert all(r["batch_id"] == "batch-1" for r in out["rows"])
        assert not asyncio.run(agent.forecast_read("published", params))["rows"]
        with pytest.raises(DataSourceUnavailableError):
            asyncio.run(agent.forecast_read("published", params))
        with pytest.raises(DataSourceUnavailableError, match="起算时间"):
            asyncio.run(agent.forecast_read("published", params))
        assert "issued_at" in service.db.fetch_one.call_args.args[0]
        assert service.cells.call_count == 8
        fallback.assert_not_awaited()


@pytest.mark.parametrize("configured", [3, 30])
def test_sql_timeout_honors_shorter_hive_configuration_and_common_ceiling(configured):
    from pyhive.hive import ttypes
    settings = AgentSettings(hive_enabled=True, hive_query_timeout_sec=configured)
    ports = AgentPorts(settings)
    params, _ = build_multi_day_history_sql(SCOPE, {"date": DAY, "slot": 79}, 5, False)
    params["engine"] = "hive"
    with patch("app.agents.hive.warehouse._connect") as connect:
        cursor = connect.return_value.cursor.return_value
        cursor.poll.return_value = SimpleNamespace(operationState=ttypes.TOperationState.FINISHED_STATE)
        cursor.description = [("p.date",), ("p.slot",), ("charge_load_kw",)]
        cursor.fetchmany.return_value = [(DAY, 79, 100.0)]
        out = asyncio.run(SqlQueryTool(ports).aexecute(dict(params, timeout_s=45)))
        assert out["status"] == "ok" and out["engine"] == "hive"
        connect.assert_called_once()
        assert 0 < connect.call_args.args[1] <= configured
        if configured > 10:
            assert connect.call_args.args[1] > 10
    # MySQL stays capped at 10s even when a larger timeout is requested.
    with patch.object(ports, "_execute_ro_sync", return_value=([{"pile_count": 250}], 5.0)) as exec_mysql:
        out_m = asyncio.run(SqlQueryTool(ports).aexecute({
            "sql": "SELECT COUNT(*) AS pile_count FROM dim_pile_info",
            "engine": "mysql",
            "timeout_s": 30,
        }))
        assert out_m["status"] == "ok" and out_m["engine"] == "mysql"
        assert 0 < exec_mysql.call_args.kwargs["timeout_s"] <= 10


def test_source_status_and_hive_coverage_gate_on_authorized_ports():
    import time
    from app.agents.query.executor import QueryExecutor
    from app.agents.runtime.execution import Access, AuthorizedPorts, Budget, SourceConstraint
    from app.schemas.chat import ModelUsage

    settings = AgentSettings(hive_enabled=True, hive_host="127.0.0.1", hive_port=1)
    real_ports = AgentPorts(settings)
    b = Budget(Access("s1", "t1"), settings, ModelUsage().model_dump(), time.monotonic() + 30)
    auth = AuthorizedPorts(real_ports, b, SourceConstraint(), "c1")
    with patch("app.agents.tools.socket.create_connection", side_effect=OSError("refused")) as conn:
        tool = SqlQueryTool(auth)
        assert tool.source_status("hive") == "unavailable"
        # Negative cache hits within 10s TTL without extra TCP probe
        assert tool.source_status("hive") == "unavailable"
        assert conn.call_count == 1

    # A successful connectivity probe cannot establish historical coverage. With no
    # proof, route directly to MySQL and never spend a read on a discarded source.
    class FakeUnreachableHivePorts:
        mode = "real"
        sources = ()
        def __init__(self):
            self.calls = []
        async def select(self, engine, sql, params=(), *, timeout_s=10, limit=500):
            self.calls.append(engine)
            if engine == "hive":
                raise DataSourceUnavailableError("HiveServer2 不可达")
            return {"rows": [
                        {"date": "2026-09-06", "slot": 79, "charge_load_kw": 120.0, "grid_count": 10, "record_count": 10, "observed_count": 10},
                        {"date": DAY, "slot": 79, "charge_load_kw": 123.4, "grid_count": 10, "record_count": 10, "observed_count": 10},
                    ],
                    "engine": "mysql", "source": "cpw_app.dws_panel", "mode": "real", "elapsed_ms": 5.0}

    fake = FakeUnreachableHivePorts()
    b2 = Budget(Access("s2", "t2"), settings, ModelUsage().model_dump(), time.monotonic() + 30)
    b2.coverage = SimpleNamespace(status=lambda *_args, **_keys: "unknown")
    auth2 = AuthorizedPorts(fake, b2, SourceConstraint(), "c2")
    task = {
        "business": True, "task_id": "h1", "goal": "history", "question": "history",
        "query_spec": SCOPE, "extra_params": {"days": 1, "metric": "charge_load_kw"},
        "source_hint": "auto", "exclude_sources": [], "window_ref": {"date": DAY, "slot": 79},
    }
    res = asyncio.run(QueryExecutor().ainvoke(
        {"task": task, "turn_id": "t2"},
        {"configurable": {"ports": auth2, "settings": settings, "deadline": b2.deadline, "budget": b2}},
    ))
    ev = res["evidence"]
    assert ev["status"] == "ok" and ev["expected_source"] == "mysql" and ev["engine"] == "mysql"
    assert fake.calls == ["mysql"] and len(b2.read_log) == 1
    assert any("覆盖证明" in note for note in ev["limitations"])

    # Explicit required_source="hive" must NEVER fallback to MySQL
    fake2 = FakeUnreachableHivePorts()
    b3 = Budget(Access("s3", "t3"), settings, ModelUsage().model_dump(), time.monotonic() + 30)
    b3.coverage = b2.coverage
    auth3 = AuthorizedPorts(fake2, b3, SourceConstraint(required="hive"), "c3")
    task_req = {**task, "source_hint": "hive", "required_source": "hive"}
    res3 = asyncio.run(QueryExecutor().ainvoke(
        {"task": task_req, "turn_id": "t3"},
        {"configurable": {"ports": auth3, "settings": settings, "deadline": b3.deadline, "budget": b3}},
    ))
    assert res3["evidence"]["status"] == "unavailable" and fake2.calls == ["hive"]


def test_course_archive_through_p4_cells_and_p2_risk(monkeypatch, tmp_path):
    """Use the checked-in rolling forecast, substituting only published storage and the realtime clock."""
    from app.agents.local_ports import SamplePorts
    from app.agents.orchestrator import AgentOrchestrator, ChatTurnRequest
    from app.services.forecast import service

    monkeypatch.setenv("CHAT_HISTORY_DB_PATH", str(tmp_path / "archive.db"))
    with np.load(Path(__file__).resolve().parents[3] / "artifacts/forecast/results.npz", allow_pickle=False) as data:
        grids = json.loads(str(data["grids"]))
        assert data["ids"].tolist() == [g["grid_id"] for g in grids]
        indices = [i for i, g in enumerate(grids) if all(g[k] == v for k, v in SCOPE.items())]
        actual = data["actual"][78, indices]
        rolling = data["rolling"][:, 79:83, indices, :]
    assert len(indices) == 40 and np.isfinite(actual).sum() == 37
    assert np.nansum(actual) == pytest.approx(4728.1)
    profiles = {grids[i]["grid_id"]: grids[i] for i in indices}

    def values(batch, slot, step):
        assert batch == "archive" and 80 <= slot <= 83 and step == slot - 79
        return {gid: (*pred.tolist(), 99999) for gid, pred in
                zip(profiles, rolling[step - 1, slot - 80], strict=True)}

    async def run():
        ports = SamplePorts()
        adapter = AgentPorts()
        ports.forecast_read = adapter.forecast_read
        agent = AgentOrchestrator(ports=ports, settings=AgentSettings(llm_enabled=False))
        with patch.object(service, "MySQLRepository") as repo, patch.object(service, "_values", values), \
                patch.object(service, "_grids", return_value=profiles):
            db = repo.return_value
            for length, text, threshold in [(1, "下个时段", .9), (4, "未来四个时段", .35)]:
                db.fetch_one.side_effect = [
                    dict(slots=length, placeholder=0, models=1, model=service.ROLLING, invalid_issuance=0),
                    dict(batch_id="archive", placeholder=0, details="{}"), dict(batch_id="archive"),
                ]
                db.fetch_all.return_value = [dict(rule_id="F-OVERLOAD", threshold=threshold, enabled=1),
                                            dict(rule_id="F-QUEUE", threshold=.8, enabled=1)]
                question = f"长海路街道最新窗口之后{text}有过载风险吗？"
                events = [e async for e in agent.stream_turn(ChatTurnRequest(
                    contract_version=2, session_id="archive", message=question))]
                data = events[-1]["data"]
                output = data["outputs"][0]
                assert output["status"] == "ok" and output["facts"]["batch_id"] == "archive"
                # Raw evidence rows stay in backend chat_evidence pool, NEVER shipped in snapshot
                assert "snapshot" not in data and all("rows" not in ev for ev in output["evidence"])
                fc_ev_meta = next(e for e in output["evidence"] if e["expected_source"] == "forecast")
                from app.agents.storage import get_chat_history_store
                evidence = get_chat_history_store().get_evidence("archive", fc_ev_meta["evidence_id"])
                assert evidence is not None and evidence["mode"] == "mock" and len(evidence["rows"]) == length * 40
                assert all("actual_kw" not in row and "error_kw" not in row for row in evidence["rows"])
                rows = output["table"]["rows"]
                assert rows[0]["grid_id"] == "133_122" and rows[0]["load_pct"] == 37.16
                capacities = np.array([p["capacity_kw"] for p in profiles.values()])
                expected = [int((rolling[i, i, :, 0] / capacities > threshold).sum()) for i in range(length)]
                assert [s["overload_count"] for s in output["facts"]["slots"]] == expected
                assert (sum(expected) == 0) == (length == 1)
    asyncio.run(run())


def test_hbase_prewarm_and_warm_cold_timing_split():
    import time as _time

    from app.agents.query.routing import LATENCY

    class FakeRepo:
        def __init__(self, *args, **kwargs):
            self.connected = False
            self.warm_calls = 0

        def warm(self):
            _time.sleep(0.015)
            self.connected = True
            self.warm_calls += 1

        def scan_street_15min(self, district, street, data_date, *, slot=None):
            return [dict(rowkey=f"{district}|{street}|{data_date}|{int(slot):02d}",
                         date=data_date, district=district, street=street, slot=slot,
                         charge_load="4777.0", grid_count="40", missing_count="3")]

        def close(self):
            self.connected = False

    ports = AgentPorts(AgentSettings(hbase_enabled=True))
    scope = dict(district="杨浦区", street="长海路街道")
    LATENCY.reset()
    try:
        with patch("app.agents.hive.mysql_ro.HBaseRepository") as repo_cls:
            repo_cls.side_effect = FakeRepo
            first = asyncio.run(ports.prewarm_hbase())
            assert first["ok"] is True and first["connection_reused"] is False
            assert first["connect_ms"] >= 5.0 and repo_cls.call_count == 1
            second = asyncio.run(ports.prewarm_hbase())
            assert second["ok"] is True and second["connection_reused"] is True
            assert second["connect_ms"] == 0.0 and repo_cls.call_count == 1

            warm = asyncio.run(ports.street_scan(**scope, date=DAY, slot=73))
            assert warm["connection_reused"] is True and warm["connect_ms"] == 0.0
            assert warm["read_ms"] >= 0.0 and warm["elapsed_ms"] >= warm["read_ms"]
            assert float(warm["rows"][0]["charge_load_kw"]) == 4777.0

            ports._reset_hbase_repo()
            cold = asyncio.run(ports.street_scan(**scope, date=DAY, slot=73))
            assert cold["connection_reused"] is False and cold["connect_ms"] >= 5.0
            assert cold["read_ms"] >= 0.0 and cold["elapsed_ms"] >= cold["connect_ms"]
            assert int(cold["rows"][0]["grid_count"]) == 40
    finally:
        ports._reset_hbase_repo()
        LATENCY.reset()


def test_hbase_tool_surfaces_total_read_and_connect_timings():
    ports = AgentPorts(AgentSettings(hbase_enabled=True))
    scope = dict(district="杨浦区", street="长海路街道")
    try:
        with patch("app.agents.hive.mysql_ro.HBaseRepository") as repo:
            repo.return_value.connected = True
            repo.return_value.scan_street_15min.return_value = [dict(
                rowkey=f"杨浦区|长海路街道|{DAY}|73", date=DAY, district="杨浦区",
                street="长海路街道", slot=73, charge_load="4777.0",
                grid_count="40", missing_count="3")]
            with patch.object(ports, "_open_hbase_repo_locked", return_value=(repo.return_value, 0.0, True)):
                out = asyncio.run(HBaseLookupTool(ports).aexecute(dict(
                    **scope, lookup_type="street_15min", date=DAY, slot=73)))
            assert out["status"] == "ok" and out["elapsed_ms"] >= out["read_ms"] >= 0.0
            assert out["connect_ms"] == 0.0 and out["connection_reused"] is True
    finally:
        ports._reset_hbase_repo()


def test_agent_ports_city_and_district_scans_map_rows_and_reject_bad_keys():
    class FakeRepo:
        connected = True

        def scan_city_15min(self, data_date, *, slot=None):
            return [dict(rowkey=f"{data_date}|73", date=data_date, slot=73,
                         charge_load="1234.5", grid_count="5000", missing_count="10")]

        def scan_district_15min(self, district, data_date, *, slot=None):
            return [dict(rowkey=f"{district}|{data_date}|73", date=data_date, district=district,
                         slot=73, charge_load="31000", grid_count="238", missing_count="4")]

        def get_city_daily(self, data_date):
            return [dict(rowkey=data_date, date=data_date, energy_kwh="2465487.45",
                         load_ratio="0.0143")]

        def get_district_daily(self, district, data_date):
            return [dict(rowkey=f"{district}|{data_date}", date=data_date, district=district,
                         energy_kwh="12345.0", load_ratio="0.02")]

        def close(self):
            pass

    ports = AgentPorts(AgentSettings(hbase_enabled=True))
    fake = FakeRepo()
    ports._hbase_repo = fake
    try:
        city = asyncio.run(ports.city_scan(DAY, slot=73))
        assert city["source"] == "HBase cpw:city_15min"
        assert float(city["rows"][0]["charge_load_kw"]) == 1234.5
        assert int(city["rows"][0]["grid_count"]) == 5000
        district = asyncio.run(ports.district_scan("杨浦区", DAY, slot=73))
        assert district["source"] == "HBase cpw:district_15min"
        assert float(district["rows"][0]["charge_load_kw"]) == 31000.0
        city_daily = asyncio.run(ports.city_scan(DAY, daily=True))
        assert city_daily["source"] == "HBase cpw:city_daily"
        assert float(city_daily["rows"][0]["energy_kwh"]) == 2465487.45
        district_daily = asyncio.run(ports.district_scan("杨浦区", DAY, daily=True))
        assert district_daily["source"] == "HBase cpw:district_daily"
        assert district_daily["rows"][0]["district"] == "杨浦区"

        fake.scan_district_15min = lambda district, data_date, *, slot=None: [dict(
            rowkey=f"虹口区|{data_date}|73", date=data_date, district="虹口区", slot=73,
            charge_load="1", grid_count="1", missing_count="0")]
        with pytest.raises(DataSourceUnavailableError, match="行键与业务字段不一致"):
            asyncio.run(ports.district_scan("杨浦区", DAY, slot=73))
    finally:
        ports._reset_hbase_repo()
