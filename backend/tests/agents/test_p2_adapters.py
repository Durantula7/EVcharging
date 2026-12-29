"""Adapter contract tests with stub drivers. These provide no live cluster evidence."""
import asyncio
import json
import time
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
from app.agents.tools import HBaseLookupTool, HiveQueryTool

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
        assert r.close.call_count == 3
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
        out = asyncio.run(HiveQueryTool(ports).aexecute(dict(params, timeout_s=20)))
        assert out["status"] == "ok" and out["source"].startswith("HiveServer2 ")
        assert out["rows"][0]["date"] == DAY and out["rows"][0]["charge_load_kw"] == 123.45
        sql, values = cursor.execute.call_args.args
        assert "长海路街道" not in sql and "%(street)s" in sql and "`date`" in sql
        assert values["street"] == "长海路街道" and values["slot"] == 79
        assert out["sql"].count(":slot") == 1
        connect.assert_called_once_with(ports.settings, 20)
        cursor.poll.return_value = SimpleNamespace(operationState=code.TIMEDOUT_STATE)
        with pytest.raises(DataSourceTimeoutError):
            asyncio.run(ports.select("hive", params["sql"], params["params"]))
        cursor.cancel.assert_called_once()
        mysql.assert_not_called()
    with pytest.raises(ValueError):
        hive_sql(params["sql"], {}, 500)
    with pytest.raises(PermissionError):
        hive_sql("select * from mysql.user", {}, 500)


def test_hive_timeout_is_configurable_and_bounded_while_mysql_stays_ten_seconds():
    from pyhive.hive import ttypes
    from app.agents.query.strategies import _execute_tool_with_budget

    settings = AgentSettings(hive_enabled=True, hive_query_timeout_sec=30)
    ports = AgentPorts(settings)
    params, _ = build_multi_day_history_sql(SCOPE, {"date": DAY, "slot": 79}, 5, False)
    params["engine"] = "hive"
    with patch("app.agents.hive.warehouse._connect") as connect:
        cursor = connect.return_value.cursor.return_value
        code = ttypes.TOperationState
        cursor.poll.return_value = SimpleNamespace(operationState=code.FINISHED_STATE)
        cursor.description = [("p.date",), ("p.slot",), ("charge_load_kw",)]
        cursor.fetchmany.return_value = []
        out = asyncio.run(HiveQueryTool(ports).aexecute(dict(params, timeout_s=60)))
        assert out["status"] == "empty"
        connect.assert_called_once_with(settings, 30)

    class FakeTool:
        def __init__(self):
            self.calls: list[dict] = []

        async def aexecute(self, call_params):
            self.calls.append(dict(call_params))
            return {"rows": [{"ok": 1}], "status": "ok"}

    hive_tool, mysql_tool = FakeTool(), FakeTool()
    hive_cfg = {"settings": settings, "deadline": time.monotonic() + 25}
    asyncio.run(_execute_tool_with_budget(
        "hive_query", {"sql": "SELECT 1", "engine": "hive"},
        tools={"hive_query": hive_tool}, configurable=hive_cfg, summary="hive",
    ))
    assert 10 < hive_tool.calls[0]["timeout_s"] <= 25
    mysql_cfg = {"settings": settings, "deadline": time.monotonic() + 25}
    asyncio.run(_execute_tool_with_budget(
        "hive_query", {"sql": "SELECT 1", "engine": "mysql"},
        tools={"hive_query": mysql_tool}, configurable=mysql_cfg, summary="mysql",
    ))
    assert mysql_tool.calls[0]["timeout_s"] == 10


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
                    session_id="archive", message=question))]
                data = events[-1]["data"]
                output = data["outputs"][0]
                assert output["status"] == "ok" and output["facts"]["batch_id"] == "archive"
                # Raw evidence rows stay in backend chat_evidence pool, NEVER shipped in snapshot
                assert "window_evidence" not in data["snapshot"]
                fc_ev_meta = next(e for e in output["evidence"] if e["expected_source"] == "forecast")
                evidence = agent.memory_manager.get_evidence("archive", fc_ev_meta["evidence_id"])
                assert evidence is not None and evidence["mode"] == "mock" and len(evidence["rows"]) == length * 40
                assert all("actual_kw" not in row and "error_kw" not in row for row in evidence["rows"])
                rows = output["table"]["rows"]
                assert rows[0]["grid_id"] == "133_122" and rows[0]["load_pct"] == 37.16
                capacities = np.array([p["capacity_kw"] for p in profiles.values()])
                expected = [int((rolling[i, i, :, 0] / capacities > threshold).sum()) for i in range(length)]
                assert [s["overload_count"] for s in output["facts"]["slots"]] == expected
                assert (sum(expected) == 0) == (length == 1)
    asyncio.run(run())
