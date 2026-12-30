"""D10/D12/D13/X04/X05: Hive routing, grid point HBase routes and explicit-source fallback."""
from __future__ import annotations

import pytest

from app.agents.hive.mysql_ro import DataSourceUnavailableError
from app.agents.llm import LLMClient
from app.agents.local_ports import SamplePorts
from app.agents.orchestrator import AgentOrchestrator
from app.schemas.chat import ChatResume, ChatTurnRequest


class HiveDownPorts:
    """SamplePorts where only Hive is unavailable; MySQL/HBase keep working."""

    mode = "mock"

    def __init__(self) -> None:
        self.sample = SamplePorts()
        self.sources: set[str] = set()
        self.calls: list[str] = []

    def __getattr__(self, name):
        return getattr(self.sample, name)

    async def select(self, engine, sql, params=(), *, timeout_s=10, limit=500):
        self.calls.append(engine)
        if engine == "hive":
            raise DataSourceUnavailableError("HiveServer2 查询失败（ConnectionRefusedError）")
        return await self.sample.select(engine, sql, params, timeout_s=timeout_s, limit=limit)


def _agent(ports, decide):
    return AgentOrchestrator(ports=ports, llm_client=LLMClient(enabled=False), decide=decide)


@pytest.mark.anyio
async def test_explicit_hive_unavailable_offers_mysql_and_resume_replays_query():
    ports = HiveDownPorts()

    async def decide(system, payload, purpose):
        if purpose == "data_plan":
            return {"tool": "query_standard_metric", "arguments": {
                "metric": "veh_count", "intent": "aggregate", "date": "2026-09-01", "group_by": [],
            }}
        obs = payload.get("observations") or []
        if not obs:
            return {"action": "call", "calls": [{"tool": "query_data", "arguments": {
                "objective": "查询2026年9月1日全市车流量总量",
                "scope": {"date": "2026-09-01"},
            }}]}
        card = obs[0]
        return {"action": "answer", "answer": card["answer"], "refs": [card["result_id"]]}

    agent = _agent(ports, decide)
    first = (await agent.handle_turn(ChatTurnRequest(
        contract_version=2, session_id="hive-switch", message="用 hive 查询 9月1日全市车流量的总量",
    ))).data
    assert first.status == "clarify", first.answer
    assert first.clarify and first.clarify.slot == "source_fallback"
    assert {o.id for o in first.clarify.options} == {"switch_mysql", "keep_hive"}
    assert "Hive" in first.answer and "MySQL" in first.answer
    assert ports.calls == ["hive"]
    assert first.outputs and first.outputs[0].facts.get("error_kind") == "unavailable"

    # Rejecting keeps the explicit Hive constraint: no MySQL read is issued.
    rejected = (await agent.handle_turn(ChatTurnRequest(
        contract_version=2, session_id="hive-switch", message="不切换",
        resume=ChatResume(turn_id=first.turn_id, choice_id="keep_hive"),
    ))).data
    assert rejected.status == "clarify" or rejected.status == "answered"
    assert ports.calls == ["hive"]

    # Confirming replays the same delegated query on MySQL and records the switch.
    second = (await agent.handle_turn(ChatTurnRequest(
        contract_version=2, session_id="hive-switch-2", message="用 hive 查询 9月1日全市车流量的总量",
    ))).data
    assert second.status == "clarify"
    resumed = (await agent.handle_turn(ChatTurnRequest(
        contract_version=2, session_id="hive-switch-2", message="改用 MySQL 重试",
        resume=ChatResume(turn_id=second.turn_id, choice_id="switch_mysql"),
    ))).data
    assert resumed.status == "answered", resumed.answer
    assert "车流量" in resumed.answer and "辆" in resumed.answer
    assert ports.calls.count("mysql") == 1
    out = resumed.outputs[0]
    assert out.status == "ok" and out.trace and out.trace[0].engine == "mysql"
    assert out.trace[0].tool == "sql_query"


@pytest.mark.anyio
async def test_single_grid_latest_snapshot_routes_to_hbase_grid_latest():
    ports = SamplePorts()

    async def decide(system, payload, purpose):
        if purpose == "data_plan":
            return {"tool": "query_standard_metric", "arguments": {
                "metric": "avg_charge_load_kw", "intent": "aggregate",
                "date": "2026-09-07", "grid_id": "125_120", "group_by": [],
            }}
        obs = payload.get("observations") or []
        if not obs:
            return {"action": "call", "calls": [{"tool": "query_data", "arguments": {
                "objective": "查询网格 125_120 最新日均充电负荷",
                "scope": {"grid_id": "125_120", "date": "2026-09-07"},
            }}]}
        return {"action": "answer", "answer": obs[0]["answer"], "refs": [obs[0]["result_id"]]}

    data = (await _agent(ports, decide).handle_turn(ChatTurnRequest(
        contract_version=2, session_id="grid-latest", message="网格 125_120 最新的日均充电负荷是多少",
    ))).data
    assert data.status == "answered", data.answer
    out = data.outputs[0]
    assert out.status == "ok" and out.trace
    assert out.trace[0].tool == "hbase_lookup" and out.trace[0].engine == "hbase"
    assert "grid_latest" in (out.trace[0].source or "")
    assert ports.calls and ports.calls[-1]["port"] == "hbase"


@pytest.mark.anyio
async def test_single_grid_date_slot_routes_to_hbase_grid_15min_point():
    ports = SamplePorts()

    async def decide(system, payload, purpose):
        if purpose == "data_plan":
            return {"tool": "query_standard_metric", "arguments": {
                "metric": "charge_load_kw", "intent": "aggregate",
                "date": "2026-09-02", "slot": 79, "grid_id": "100_122", "group_by": [],
            }}
        obs = payload.get("observations") or []
        if not obs:
            return {"action": "call", "calls": [{"tool": "query_data", "arguments": {
                "objective": "查询网格 100_122 在 2026-09-02 19:30 的充电负荷",
                "scope": {"grid_id": "100_122", "date": "2026-09-02", "slot": 79},
            }}]}
        return {"action": "answer", "answer": obs[0]["answer"], "refs": [obs[0]["result_id"]]}

    data = (await _agent(ports, decide).handle_turn(ChatTurnRequest(
        contract_version=2, session_id="grid-point", message="网格 100_122 在 2026-09-02 19:30 的充电负荷是多少",
    ))).data
    assert data.status == "answered", data.answer
    out = data.outputs[0]
    assert out.status == "ok" and out.trace
    assert out.trace[0].tool == "hbase_lookup" and out.trace[0].engine == "hbase"
    assert "grid_15min" in (out.trace[0].source or "")
    assert ports.calls and ports.calls[-1]["port"] == "hbase"
    assert "2026-09-02" in out.answer and "19:30" in out.answer


def test_single_grid_day_curve_routes_to_hbase_grid_15min_prefix_scan():
    import asyncio

    ports = SamplePorts()

    async def decide(system, payload, purpose):
        if purpose == "data_plan":
            return {"tool": "query_standard_metric", "arguments": {
                "metric": "charge_load_kw", "intent": "time", "group_by": ["slot"],
                "date": "2026-09-02", "grid_id": "100_122",
            }}
        obs = payload.get("observations") or []
        if not obs:
            return {"action": "call", "calls": [{"tool": "query_data", "arguments": {
                "objective": "查询网格 100_122 在 2026-09-02 全天的充电负荷曲线",
                "scope": {"grid_id": "100_122", "date": "2026-09-02"},
            }}]}
        return {"action": "answer", "answer": obs[0]["answer"], "refs": [obs[0]["result_id"]]}

    async def run():
        return (await _agent(ports, decide).handle_turn(ChatTurnRequest(
            contract_version=2, session_id="grid-curve",
            message="网格 100_122 在 2026-09-02 全天的充电负荷曲线",
        ))).data

    data = asyncio.run(run())
    assert data.status == "answered", data.answer
    out = data.outputs[0]
    assert out.status == "ok" and out.trace
    assert out.trace[0].tool == "hbase_lookup" and out.trace[0].engine == "hbase"
    assert "grid_15min" in (out.trace[0].source or "")
    assert out.table and len(out.table.rows) == 96
    assert ports.calls and ports.calls[-1]["port"] == "hbase"


def test_hive_timeout_keeps_safe_specific_message():
    import asyncio

    from app.agents.settings import AgentSettings
    from app.agents.tools import SqlQueryTool

    class TimeoutPorts:
        def __init__(self):
            self.settings = AgentSettings(hive_enabled=True, hive_query_timeout_sec=12)

        async def select(self, engine, sql, params=(), *, timeout_s=10, limit=500):
            raise TimeoutError("query took too long")

    result = asyncio.run(SqlQueryTool(TimeoutPorts()).aexecute({
        "engine": "hive", "sql": "SELECT COUNT(*) AS n FROM dim_grid", "params": {}, "limit": 1,
    }))
    assert result["status"] == "timeout" and result["error_kind"] == "timeout"
    assert result["error"].startswith("Hive 查询超时") and result["elapsed_ms"] > 0


def test_legacy_hive_query_state_and_registry_execute_as_canonical_sql_query():
    import asyncio

    from app.agents.query.strategies import execute_or_generate_node
    from app.agents.settings import AgentSettings
    from app.agents.tools import SqlQueryTool

    ports = SamplePorts()
    legacy_tools = {"hive_query": SqlQueryTool(ports)}
    state = {
        "task": {
            "task_id": "legacy-1", "question": "legacy", "summary": "legacy",
            "source_hint": "auto", "exclude_sources": [],
        },
        "tool_name": "hive_query",
        "strategy": "tool_lookup",
        "params": {"sql": "SELECT COUNT(*) AS n FROM dim_grid", "engine": "mysql", "limit": 1},
        "expected_source": "mysql",
    }
    out = asyncio.run(execute_or_generate_node(
        state,
        {"configurable": {"tools": legacy_tools, "ports": ports, "settings": AgentSettings()}},
    ))
    assert out["tool_result"]["status"] == "ok"
    assert out["trace"] and out["trace"][0]["tool"] == "sql_query"
    assert out["trace"][0]["engine"] == "mysql"
