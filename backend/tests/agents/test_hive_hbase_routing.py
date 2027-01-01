"""D10/D12/D13/X04/X05: Hive routing, grid point HBase routes and explicit-source fallback."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.agents.hive.mysql_ro import DataSourceUnavailableError, HBaseUnreachableError
from app.agents.llm import LLMClient
from app.agents.local_ports import SamplePorts
from app.agents.orchestrator import AgentOrchestrator
from app.agents.query.executor import QueryExecutor
from app.agents.tools import build_default_tool_registry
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
    assert first.outputs and first.outputs[0].facts.get("error_kind") == "unreachable"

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
    assert out.trace[0].params["rowkey"] == "125_120" and out.trace[0].read_id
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
    assert out.trace[0].params["rowkey"] == "100_122|2026-09-02|79" and out.trace[0].read_id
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
    assert out.trace[0].params["row_prefix"] == "100_122|2026-09-02|" and out.trace[0].read_id
    assert out.table and len(out.table.rows) == 96
    assert ports.calls and ports.calls[-1]["port"] == "hbase"


@pytest.mark.anyio
@pytest.mark.parametrize("status,policy,expected", [
    ("verified", {}, "hbase"),
    ("unknown", {}, "mysql"),
    ("unknown", {"preferred_source": "hbase"}, "mysql"),
    ("unknown", {"required_source": "hbase"}, "hbase"),
    ("uncovered", {}, "mysql"),
    ("uncovered", {"required_source": "hbase"}, None),
    ("verified", {"exclude_sources": ["hbase"]}, "mysql"),
    ("verified", {"preferred_source": "mysql"}, "mysql"),
])
async def test_point_eligibility_is_checked_before_connecting(status, policy, expected):
    # The synthetic adapter exercises the real-source policy while all reads
    # remain local. Only the injected coverage object vouches for this key.
    ports = SamplePorts()
    ports.mode = "real"
    ports._hbase_repo = SimpleNamespace(_conn=object())  # prewarmed shared connection
    tools = build_default_tool_registry(ports)
    probe = tools["hbase_lookup"].source_status = Mock(return_value="ready")
    def coverage(engine, table, **keys):
        if engine == "hbase":
            assert table == "grid_15min"
            assert keys["grid_id"] == "100_122" and keys["date"] == "2026-09-07"
            return status
        return "verified"
    cfg = dict(ports=ports, tools=tools, budget=SimpleNamespace(coverage=SimpleNamespace(status=coverage)))
    task = dict(question="网格 100_122 充电负荷", action="query_standard_metric", **policy,
                query_spec=dict(grid_id="100_122", date="2026-09-07", slot=79, metric="charge_load_kw"))
    try:
        result = (await QueryExecutor().ainvoke({"task": task}, {"configurable": cfg}))["evidence"]
        assert [call["port"] for call in ports.calls] == ([expected] if expected else [])
        if expected:
            assert result["status"] == "ok" and result["rows"] == [{"charge_load_kw": 0}]
            if expected == "hbase":
                assert result["scope"] == {"district": "杨浦区", "street": "长海路街道", "grid_id": "100_122"}
        else:
            assert result["status"] == "unavailable" and result["actual_source"] == "未执行"
        assert probe.call_count == int(expected == "hbase" and not policy.get("required_source"))
    finally:
        ports.db.close()


class StaleWarmHBasePorts(SamplePorts):
    """A warm HBase connection exists in memory but its socket is stale/unreachable."""

    def __init__(self) -> None:
        super().__init__()
        self._hbase_repo = SimpleNamespace(_conn=object())

    async def street_scan(self, *args, **kwargs):
        await self._record("hbase", **kwargs)
        raise HBaseUnreachableError("HBase 不可达（TTransportException）")


async def _street_curve_decide(system, payload, purpose):
    if purpose == "data_plan":
        return {"tool": "query_standard_metric", "arguments": {
            "metric": "charge_load_kw", "intent": "time", "group_by": ["slot"],
            "district": "杨浦区", "street": "长海路街道", "date": "2026-09-07",
        }}
    obs = payload.get("observations") or []
    if not obs:
        return {"action": "call", "calls": [{"tool": "query_data", "arguments": {
            "objective": "查询杨浦区长海路街道2026年9月7日全天（96段）充电负荷曲线",
            "scope": {"district": "杨浦区", "street": "长海路街道", "date": "2026-09-07"},
        }}]}
    return {"action": "answer", "answer": "已核对全天负荷曲线。",
            "refs": [o["result_id"] for o in obs if o.get("status") in ("ok", "empty", "partial")]}


@pytest.mark.anyio
async def test_optional_cost_chosen_hbase_failure_falls_back_to_mysql():
    ports = StaleWarmHBasePorts()
    data = (await _agent(ports, _street_curve_decide).handle_turn(ChatTurnRequest(
        contract_version=2, session_id="hbase-auto-fallback", message="看长海路街道 9 月 7 日全天负荷",
    ))).data
    assert data.status == "answered", data.answer
    assert data.unmet == []
    assert data.usage.reads == 2
    # The failed HBase attempt and the successful MySQL fallback are both recorded.
    assert [(r.engine, r.status) for r in (data.read_log or [])] == [
        ("hbase", "failed"), ("mysql", "ok"),
    ]
    out = data.outputs[0]
    assert out.status == "ok" and out.table and len(out.table.rows) == 96
    assert [(t.tool, t.status, t.engine) for t in out.trace] == [
        ("hbase_lookup", "failed", "hbase"), ("sql_query", "ok", "mysql"),
    ]
    assert any("自动回退 MySQL" in note for note in out.limitations)
    titles = [(p.title, p.status) for p in data.progress if p.kind in ("route", "observe")]
    assert ("选源评分 → HBase", "ok") in titles
    assert ("物理读取 HBase · 0 行", "failed") in titles
    assert ("选源评分 → MySQL", "ok") in titles
    assert any(title.startswith("物理读取 MySQL") and status == "ok" for title, status in titles)
    ports.db.close()


@pytest.mark.anyio
async def test_explicit_hbase_failure_never_silently_falls_back_to_mysql():
    ports = StaleWarmHBasePorts()
    data = (await _agent(ports, _street_curve_decide).handle_turn(ChatTurnRequest(
        contract_version=2, session_id="hbase-explicit-fallback",
        message="用 hbase 查长海路街道 9 月 7 日全天负荷",
    ))).data
    assert data.status in ("failed", "partial")
    assert all(r.engine == "hbase" for r in (data.read_log or []))
    assert not any(r.engine == "mysql" and r.status == "ok" for r in (data.read_log or []))
    assert any("HBase" in line for line in [data.answer, *data.unmet])
    ports.db.close()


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


def test_retired_sql_alias_cannot_execute():
    import asyncio

    from app.agents.query.strategies import execute_or_generate_node
    from app.agents.settings import AgentSettings
    from app.agents.tools import SqlQueryTool

    ports = SamplePorts()
    tools = {"sql_query": SqlQueryTool(ports)}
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
        {"configurable": {"tools": tools, "ports": ports, "settings": AgentSettings()}},
    ))
    assert out["tool_result"]["status"] == "unavailable"
    assert not ports.calls
    ports.db.close()


@pytest.mark.anyio
async def test_street_single_day_slot_routes_to_hbase_point_and_preserves_coverage():
    ports = SamplePorts()
    expected = ports._rows(
        "SELECT sum(charge_load_kw) charge_load_kw, count(*) grid_count, sum(missing_power) missing_count "
        "FROM dws_panel JOIN dim_grid USING(grid_id) "
        "WHERE district=? AND street=? AND date=? AND slot=?",
        ("杨浦区", "长海路街道", "2026-09-07", 73),
    )[0]

    async def decide(system, payload, purpose):
        if purpose == "data_plan":
            return {"tool": "query_standard_metric", "arguments": {
                "metric": "charge_load_kw", "intent": "aggregate", "group_by": [],
                "district": "杨浦区", "street": "长海路街道", "date": "2026-09-07", "slot": 73,
            }}
        obs = payload.get("observations") or []
        if not obs:
            return {"action": "call", "calls": [{"tool": "query_data", "arguments": {
                "objective": "杨浦区长海路街道 2026-09-07 18:00 的充电负荷",
                "scope": {"district": "杨浦区", "street": "长海路街道", "date": "2026-09-07", "slot": 73},
            }}]}
        return {"action": "answer", "answer": obs[0]["answer"], "refs": [obs[0]["result_id"]]}

    data = (await _agent(ports, decide).handle_turn(ChatTurnRequest(
        contract_version=2, session_id="street-point", message="长海路街道 2026-09-07 18:00 的充电负荷",
    ))).data
    assert data.status == "answered", data.answer
    out = data.outputs[0]
    assert out.status == "ok" and out.trace
    assert out.trace[0].tool == "hbase_lookup" and out.trace[0].engine == "hbase"
    assert out.trace[0].params["lookup_type"] == "street_15min"
    assert out.trace[0].params["rowkey"] == f"杨浦区|长海路街道|{"2026-09-07"}|73"
    assert out.table and out.table.rows == [{
        "date": "2026-09-07", "slot": 73, "district": "杨浦区", "street": "长海路街道",
        "charge_load_kw": expected["charge_load_kw"],
    }]
    assert out.facts["single_value"] == pytest.approx(expected["charge_load_kw"])
    assert out.facts["observed_count"] == int(expected["grid_count"]) - int(expected["missing_count"])
    assert out.facts["expected_count"] == int(expected["grid_count"])
    assert out.evidence[0].route["chosen"] == "hbase"
    assert out.evidence[0].route["features"]["point_kind"] == "street_point"
    assert f"覆盖 {out.facts['observed_count']}/{out.facts['expected_count']} 个网格" in out.answer
    assert ports.calls and ports.calls[-1]["port"] == "hbase"
    ports.db.close()


def _standard_decide(arguments, objective):
    async def decide(system, payload, purpose):
        if purpose == "data_plan":
            return {"tool": "query_standard_metric", "arguments": arguments}
        obs = payload.get("observations") or []
        if not obs:
            scope = {k: v for k, v in arguments.items()
                     if k in ("district", "street", "grid_id", "date", "slot")}
            return {"action": "call", "calls": [{"tool": "query_data", "arguments": {
                "objective": objective, "scope": scope,
            }}]}
        return {"action": "answer", "answer": obs[0]["answer"], "refs": [obs[0]["result_id"]]}
    return decide


@pytest.mark.anyio
@pytest.mark.parametrize("case,arguments,message,lookup,field,value,length", [
    ("district_curve",
     {"metric": "charge_load_kw", "intent": "time", "group_by": ["slot"],
      "district": "杨浦区", "date": "2026-09-07"},
     "杨浦区 2026-09-07 全天充电负荷曲线", "district_15min", "row_prefix",
     "杨浦区|2026-09-07|", 96),
    ("city_curve",
     {"metric": "charge_load_kw", "intent": "time", "group_by": ["slot"], "date": "2026-09-07"},
     "全市 2026-09-07 全天充电负荷曲线", "city_15min", "row_prefix",
     "2026-09-07|", 96),
    ("district_point",
     {"metric": "charge_load_kw", "intent": "aggregate", "group_by": [],
      "district": "杨浦区", "date": "2026-09-07", "slot": 73},
     "杨浦区 2026-09-07 18:00 的充电负荷", "district_15min", "rowkey",
     "杨浦区|2026-09-07|73", 1),
    ("city_point",
     {"metric": "charge_load_kw", "intent": "aggregate", "group_by": [],
      "date": "2026-09-07", "slot": 73},
     "全市 2026-09-07 18:00 的充电负荷", "city_15min", "rowkey",
     "2026-09-07|73", 1),
    ("district_daily",
     {"metric": "energy_kwh", "intent": "aggregate", "group_by": ["district"],
      "district": "杨浦区", "date": "2026-09-07"},
     "杨浦区 2026-09-07 的充电量", "district_daily", "rowkey",
     "杨浦区|2026-09-07", 1),
    ("city_daily",
     {"metric": "energy_kwh", "intent": "aggregate", "group_by": [], "date": "2026-09-07"},
     "全市 2026-09-07 的充电量", "city_daily", "rowkey",
     "2026-09-07", 1),
])
async def test_area_and_city_hbase_paths_route_and_return_verified_rows(
    case, arguments, message, lookup, field, value, length,
):
    ports = SamplePorts()
    data = (await _agent(ports, _standard_decide(arguments, message)).handle_turn(
        ChatTurnRequest(contract_version=2, session_id=f"hbase-{case}", message=message)
    )).data
    assert data.status == "answered", (case, data.answer)
    out = data.outputs[0]
    assert out.status == "ok" and out.trace, (case, out)
    trace = out.trace[0]
    assert trace.tool == "hbase_lookup" and trace.engine == "hbase"
    assert trace.params["lookup_type"] == lookup and trace.params[field] == value
    assert f"hbase.{lookup}" in (trace.source or "") or f"cpw:{lookup}" in (trace.source or "")
    assert out.table and len(out.table.rows) == length
    assert ports.calls and ports.calls[-1]["port"] == "hbase"
    if lookup.endswith("_15min"):
        assert out.evidence[0].route["chosen"] == "hbase"
        assert out.evidence[0].route["access_path_id"] == (
            "district_15min_curve" if case == "district_curve" else
            "city_15min_curve" if case == "city_curve" else
            "district_point" if case == "district_point" else "city_point"
        )
    else:
        assert out.evidence[0].route["access_path_id"] == lookup
    if case == "district_point":
        assert out.facts["single_value"] is not None
        assert 0 < out.facts["observed_count"] <= out.facts["expected_count"]
    ports.db.close()
