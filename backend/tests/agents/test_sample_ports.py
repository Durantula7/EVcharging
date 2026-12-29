import asyncio

import pytest

from app.agents.local_ports import DAY, SamplePorts
from app.agents.tools import build_default_tool_registry
from app.agents.orchestrator import AgentOrchestrator
from app.agents.settings import AgentSettings

SCOPE = dict(district="杨浦区", street="长海路街道")


def test_sample_ports_are_opt_in_and_read_raw_observations():
    with pytest.raises(ValueError):
        AgentSettings(chat_sample_ports="all", app_env="production")
    agent = AgentOrchestrator(settings=AgentSettings(chat_sample_ports="all"))
    assert len(build_default_tool_registry(ports=agent.ports)) == 4
    assert {tool.source_status() for tool in build_default_tool_registry(ports=agent.ports).values()} == {"mock"}
    ports = agent.ports

    async def run():
        daily = await ports.street_scan(**SCOPE, date=DAY)
        assert len(daily["rows"]) == 96 and daily["mode"] == "mock"
        assert daily["rows"][78]["missing_count"] == 3
        assert not (await ports.street_scan("浦东新区", "长海路街道", DAY))["rows"]
        readings = await ports.select("hive", "SELECT * FROM dws_panel WHERE slot=:p AND date=:d",
                                      {"p": 79, "d": DAY})
        assert any(r["charge_load_kw"] == 0 and not r["missing_power"] for r in readings["rows"])
        assert sum(r["missing_power"] for r in readings["rows"]) == 3
        assert (await ports.realtime_read("overview", SCOPE))["rows"][0]["completed"]
        assert len((await ports.forecast_read("heatmap", dict(SCOPE, slot=80)))["rows"]) == 40
        assert [x["port"] for x in ports.calls] == ["hbase", "hbase", "hive", "realtime", "forecast"]
        assert not (await ports.realtime_read("completed", dict(SCOPE, date="2026-09-06")))["rows"]
        assert (await ports.realtime_read("overview", dict(SCOPE, slot=73)))["rows"][0]["slot"] == 73

    asyncio.run(run())


def test_mixed_status_does_not_count_samples_or_mysql_as_hive():
    agent = AgentOrchestrator(settings=AgentSettings(chat_sample_ports="mysql,realtime,forecast",
                                                     hive_enabled=False, hbase_enabled=False))
    assert build_default_tool_registry(ports=agent.ports)["hive_query"].source_status() == "mock"
    assert build_default_tool_registry(ports=agent.ports)["hive_query"].source_status("hive") == "unavailable"
    assert build_default_tool_registry(ports=agent.ports)["hbase_lookup"].source_status() == "unavailable"


def test_sample_failure_cases():
    async def run():
        for scenario, field, value in [("pending", "completed", False), ("stale", "stale", True)]:
            assert (await SamplePorts(scenario).realtime_read("overview"))["rows"][0][field] is value
        assert not (await SamplePorts("no_forecast").forecast_read("heatmap"))["rows"]
        assert not (await SamplePorts().forecast_read("heatmap", {"date": "2026-09-08"}))["rows"]
        with pytest.raises(TimeoutError):
            await SamplePorts("forecast_timeout").forecast_read("alerts")
        assert (await SamplePorts().select("mysql", "SELECT grid_id FROM dim_grid", limit=2))["truncated"]

    asyncio.run(run())
