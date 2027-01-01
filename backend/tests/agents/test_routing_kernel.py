"""Lightweight hybrid routing kernel: authority, proof, pure cost and telemetry."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.agents.local_ports import DAY, SamplePorts
from app.agents.query.routing import INFLIGHT, LATENCY, route, telemetry_key
from app.agents.tools import SQL_TOOL_NAME, build_default_tool_registry


def _plan(*, goal="aggregate", tables=("dws_panel",), spec=None, window=None,
          scope=None, filters=None, strategy="semantic"):
    query_spec = dict(spec or {"metric": "charge_load_kw", "intent": "aggregate", "group_by": []})
    return {
        "strategy": strategy, "tool_name": SQL_TOOL_NAME, "goal": goal,
        "expected_source": "auto", "params": {}, "sql": "SELECT 1", "display_sql": "SELECT 1",
        "scope": scope or {}, "window": window or {},
        "semantic_summary": {
            "tables": list(tables), "query_spec": query_spec,
            "filters": filters or {**query_spec, **window},
        },
    }


def _route(ports, plan, task=None, *, cfg=None, tools=None):
    registry = tools or build_default_tool_registry(ports)
    config = {"ports": ports, "tools": registry}
    if cfg:
        config.update(cfg)
    route(plan, task or {"source_hint": "auto"}, config, registry)
    return plan["route_decision"]


def _city_plan(start: str, end: str = DAY):
    filters = {"date_range": [start, end]}
    return _plan(
        goal="aggregate", tables=("dws_panel",),
        spec={"metric": "veh_count", "intent": "time", "group_by": ["date", "slot"],
              "date_range": filters["date_range"]},
        window={"date_range": filters["date_range"]}, filters=filters,
    )


def _warm_hbase(ports):
    """Simulate an already prewarmed shared HBase connection on a test double."""
    ports._hbase_repo = SimpleNamespace(_conn=object())


def _verified_point(ports, *, tables=("dws_panel",)):
    tools = build_default_tool_registry(ports)
    tools["hbase_lookup"].source_status = Mock(return_value="ready")
    spec = {"metric": "charge_load_kw", "intent": "aggregate", "group_by": [],
            "grid_id": "100_122", "date": "2026-09-07", "slot": 79}
    plan = _plan(tables=tables, spec=spec, window={"date": "2026-09-07", "slot": 79},
                 scope={"grid_id": "100_122"},
                 filters={"grid_id": "100_122", "date": "2026-09-07", "slot": 79})
    cfg = {"budget": SimpleNamespace(coverage=SimpleNamespace(status=lambda *a, **k: "verified"))}
    return plan, cfg, tools


def test_narrow_history_and_seven_day_scan_use_mysql_while_twelve_day_uses_hive():
    ports = SamplePorts()
    try:
        filters = {
            "district": "杨浦区", "street": "长海路街道",
            "date_range": ["2026-09-02", DAY], "slot": 79,
        }
        narrow = _plan(
            goal="history", tables=("dws_panel", "dim_grid"),
            spec={"metric": "charge_load_kw", "intent": "aggregate", "group_by": [],
                  "date_range": filters["date_range"], "slot": 79},
            window={"date": DAY, "slot": 79, "date_range": filters["date_range"]},
            scope={"district": "杨浦区", "street": "长海路街道"}, filters=filters,
        )
        decision = _route(ports, narrow)
        assert narrow["expected_source"] == "mysql" and narrow["params"]["engine"] == "mysql"
        assert decision["mode"] == "cost" and decision["reason_code"] == "lowest_cost"
        assert decision["features"]["days"] == 6 and decision["features"]["scope_level"] == "street"
        assert decision["features"]["estimated_rows"] < 2000
        assert "hive" in {c["engine"] for c in decision["candidates"]}

        # Seven days / 3.36M rows is still within MySQL's comfortable range for
        # this single-node deployment; Hive's fixed Tez overhead loses on prior.
        seven = _city_plan("2026-09-01")
        decision = _route(ports, seven)
        assert seven["expected_source"] == "mysql" and decision["chosen"] == "mysql"
        assert decision["features"]["days"] == 7
        assert all("preference_ms" not in c for c in decision["candidates"])

        # Only a genuinely larger scan wins on Hive's lower per-row prior.
        large = _city_plan("2026-08-27")
        decision = _route(ports, large)
        assert large["expected_source"] == "hive" and decision["chosen"] == "hive"
        assert decision["features"]["days"] == 12 and decision["features"]["effective_rows"] >= 5_000_000
        costs = {c["engine"]: c["score_ms"] for c in decision["candidates"] if c.get("eligible")}
        assert costs["hive"] < costs["mysql"]
        assert all(c["cost_source"] == "prior" for c in decision["candidates"] if c.get("eligible"))
    finally:
        ports.db.close()


def test_single_day_city_curve_matches_registered_hbase_path_when_warm():
    ports = SamplePorts()
    try:
        filters = {"date": DAY}
        plan = _plan(
            spec={"metric": "charge_load_kw", "intent": "time", "group_by": ["slot"], "date": DAY},
            window={"date": DAY}, filters=filters,
        )
        decision = _route(ports, plan)
        assert plan["expected_source"] == "hbase" and plan["tool_name"] == "hbase_lookup"
        assert plan["goal"] == "curve"
        assert plan["params"]["lookup_type"] == "city_15min"
        assert plan["params"]["row_prefix"] == f"{DAY}|"
        assert decision["chosen"] == "hbase" and decision["mode"] == "cost"
        assert decision["access_path_id"] == "city_15min_curve"
        assert decision["resolved_access_path_id"] == "city_15min_curve"
        assert decision["features"]["access_path_id"] == "city_15min_curve"

        # The same route still falls back to SQL when HBase is not authorized.
        excluded = _plan(
            spec={"metric": "charge_load_kw", "intent": "time", "group_by": ["slot"], "date": DAY},
            window={"date": DAY}, filters=filters,
        )
        decision = _route(ports, excluded, {"source_hint": "auto", "exclude_sources": ["hbase"]})
        assert excluded["expected_source"] == "mysql" and decision["chosen"] == "mysql"
        assert decision["access_path_id"] is None
    finally:
        ports.db.close()


def test_explicit_preferred_and_excluded_constraints_override_cost():
    ports = SamplePorts()
    try:
        plan = _city_plan("2026-08-27")  # Hive wins on cost, but constraints win first
        decision = _route(ports, plan, {"source_hint": "auto", "required_source": "mysql"})
        assert plan["expected_source"] == "mysql" and decision["mode"] == "explicit"
        assert decision["reason_code"] == "explicit_source"

        plan = _city_plan("2026-08-27")
        decision = _route(ports, plan, {"source_hint": "auto", "preferred_source": "hive"})
        assert plan["expected_source"] == "hive" and decision["mode"] == "preferred"
        assert decision["reason_code"] == "preferred_source"

        plan = _city_plan("2026-08-27")
        decision = _route(ports, plan, {"source_hint": "auto", "exclude_sources": ["hive"]})
        assert plan["expected_source"] == "mysql" and decision["chosen"] == "mysql"
        assert any(c["engine"] == "hive" and not c.get("eligible") and c["reason_code"] == "not_allowed"
                   for c in decision["candidates"])

        plan = _city_plan("2026-09-01")  # MySQL wins on cost, preferred Hive obeyed
        decision = _route(ports, plan, {"source_hint": "auto", "preferred_source": "hive"})
        assert plan["expected_source"] == "hive" and decision["mode"] == "preferred"

        narrow = _plan(goal="history", tables=("dws_panel",), spec={"metric": "charge_load_kw",
                      "intent": "aggregate", "group_by": [], "date": DAY}, window={"date": DAY})
        decision = _route(ports, narrow, {"source_hint": "auto", "required_source": "hive"})
        assert narrow["expected_source"] == "hive" and decision["mode"] == "explicit"
    finally:
        ports.db.close()


def test_verified_point_uses_registered_hbase_path_and_explains_route():
    ports = SamplePorts()
    ports.mode = "real"
    _warm_hbase(ports)
    LATENCY.reset()
    INFLIGHT.reset()
    try:
        plan, cfg, tools = _verified_point(ports)
        decision = _route(ports, plan, cfg=cfg, tools=tools)
        assert plan["expected_source"] == "hbase" and plan["tool_name"] == "hbase_lookup"
        assert decision["chosen"] == "hbase" and decision["mode"] == "cost"
        assert decision["features"]["point_kind"] == "grid_15min"
        assert decision["features"]["access_path_id"] == "grid_15min_point"
        assert decision["access_path_id"] == "grid_15min_point"
        hbase = next(c for c in decision["candidates"] if c["engine"] == "hbase")
        assert hbase["table"] == "grid_15min" and hbase["scan_kind"] == "point"
        assert hbase["telemetry_key"] == "hbase:grid_15min_point"
        assert hbase["cost_source"] == "prior" and hbase["connection_state"] == "warm"
        assert decision["hbase_connection"] == "warm"

        plan2, cfg2, tools2 = _verified_point(ports)
        cfg2["budget"].coverage = SimpleNamespace(status=lambda *a, **k: "unknown")
        decision = _route(ports, plan2, cfg=cfg2, tools=tools2)
        assert plan2["expected_source"] == "mysql" and decision["chosen"] == "mysql"
        assert decision["resolved_access_path_id"] == "grid_15min_point"
        assert decision["access_path_id"] is None
    finally:
        LATENCY.reset()
        INFLIGHT.reset()
        ports.db.close()


def test_recent_real_latency_telemetry_can_shift_cost_choice():
    ports = SamplePorts()
    LATENCY.reset()
    try:
        static = _route(ports, _city_plan("2026-09-01"))
        assert static["chosen"] == "mysql"
        key = telemetry_key("hive", static["features"])
        assert key.startswith("sql:large:") and "custom=0" in key
        for _ in range(2):
            LATENCY.record("hive", 400.0, key)
        decision = _route(ports, _city_plan("2026-09-01"))
        assert decision["chosen"] == "hive" and decision["mode"] == "cost"
        hive = next(c for c in decision["candidates"] if c["engine"] == "hive")
        assert hive["observed_ms"] == 400.0 and hive["observed_samples"] == 2
        assert hive["cost_source"] == "telemetry" and hive["telemetry_key"] == key
        assert hive["cost_ms"] < static["score_ms"]
    finally:
        LATENCY.reset()
        ports.db.close()


def test_hive_telemetry_is_scoped_to_the_same_workload_class():
    ports = SamplePorts()
    LATENCY.reset()
    try:
        static = _route(ports, _city_plan("2026-09-01"))
        correct = telemetry_key("hive", static["features"])
        for _ in range(2):
            LATENCY.record("hive", 100.0, "sql:tiny:join=0:custom=0")
        unrelated = _route(ports, _city_plan("2026-09-01"))
        assert unrelated["chosen"] == "mysql"
        hive = next(c for c in unrelated["candidates"] if c["engine"] == "hive")
        assert hive["cost_source"] == "prior" and hive["observed_ms"] is None

        for _ in range(2):
            LATENCY.record("hive", 1500.0, correct)
        warm = _route(ports, _city_plan("2026-09-01"))
        assert warm["chosen"] == "hive"
        hive = next(c for c in warm["candidates"] if c["engine"] == "hive")
        assert hive["cost_source"] == "telemetry" and hive["observed_ms"] == 1500.0
    finally:
        LATENCY.reset()
        ports.db.close()


def test_route_decision_is_attached_to_executed_evidence():
    from app.agents.query.executor import QueryExecutor
    ports = SamplePorts()
    try:
        task = {"question": "全市充电桩数量", "action": "query_standard_metric",
                "query_spec": {"metric": "pile_count"}}
        result = asyncio.run(QueryExecutor().ainvoke({"task": task}, {"configurable": {"ports": ports}}))
        evidence = result["evidence"]
        assert evidence["route"]["chosen"] == evidence["engine"]
        assert evidence["route"]["mode"] in ("cost", "preferred", "explicit")
    finally:
        ports.db.close()


def test_street_single_day_slot_routes_to_hbase_point():
    ports = SamplePorts()
    ports.mode = "real"
    _warm_hbase(ports)
    try:
        tools = build_default_tool_registry(ports)
        tools["hbase_lookup"].source_status = Mock(return_value="ready")
        spec = {"metric": "charge_load_kw", "intent": "aggregate", "group_by": [],
                "district": "杨浦区", "street": "长海路街道", "date": DAY, "slot": 73}
        plan = _plan(tables=("dws_panel", "dim_grid"), spec=spec,
                     window={"date": DAY, "slot": 73},
                     scope={"district": "杨浦区", "street": "长海路街道"},
                     filters={"district": "杨浦区", "street": "长海路街道", "date": DAY, "slot": 73})
        seen = []

        def status(engine, table, **keys):
            seen.append((engine, table, keys))
            return "verified"

        decision = _route(ports, plan, cfg={"budget": SimpleNamespace(coverage=SimpleNamespace(status=status))},
                          tools=tools)
        assert plan["expected_source"] == "hbase" and plan["tool_name"] == "hbase_lookup"
        assert plan["goal"] == "street_point"
        assert plan["params"] == {"lookup_type": "street_15min", "district": "杨浦区",
                                  "street": "长海路街道", "date": DAY, "slot": 73,
                                  "rowkey": f"杨浦区|长海路街道|{DAY}|73"}
        assert decision["chosen"] == "hbase" and decision["features"]["point_kind"] == "street_point"
        assert decision["access_path_id"] == "street_point"
        assert decision["hbase_table"] == "street_15min"
        assert decision["scan_kind"] == "point"
        assert ("hbase", "street_15min", {"date": DAY, "date_range": None}) in seen
        hbase = next(c for c in decision["candidates"] if c["engine"] == "hbase")
        assert hbase["lookup"] == "street_point" and hbase["access_path_id"] == "street_point"
    finally:
        ports.db.close()


def test_hbase_point_can_lose_to_mysql_on_pressure_or_telemetry():
    ports = SamplePorts()
    ports.mode = "real"
    _warm_hbase(ports)
    LATENCY.reset()
    INFLIGHT.reset()
    try:
        baseline, cfg, tools = _verified_point(ports)
        decision = _route(ports, baseline, cfg=cfg, tools=tools)
        assert decision["chosen"] == "hbase"

        # One in-flight HBase read adds 80ms pressure: 45 + 80 > MySQL 90.
        INFLIGHT.begin("hbase")
        pressured, cfg2, tools2 = _verified_point(ports)
        decision = _route(ports, pressured, cfg=cfg2, tools=tools2)
        assert decision["chosen"] == "mysql"
        hbase = next(c for c in decision["candidates"] if c["engine"] == "hbase")
        assert hbase["eligible"] is True and hbase["pressure_ms"] == 80.0
        assert hbase["score_ms"] == 150.0 and hbase["cost_source"] == "prior"
        INFLIGHT.reset("hbase")

        # Slow observed HBase telemetry (blended 2522.5ms) also loses on score.
        for _ in range(2):
            LATENCY.record("hbase", 5000.0, "hbase:grid_15min_point")
        slow, cfg3, tools3 = _verified_point(ports, tables=("dws_panel", "dim_grid"))
        decision = _route(ports, slow, cfg=cfg3, tools=tools3)
        assert decision["chosen"] == "mysql"
        hbase = next(c for c in decision["candidates"] if c["engine"] == "hbase")
        assert hbase["cost_source"] == "telemetry" and hbase["observed_ms"] == 5000.0
        assert hbase["cost_ms"] == pytest.approx(2535.0)
        mysql = next(c for c in decision["candidates"] if c["engine"] == "mysql")
        assert mysql["score_ms"] < hbase["score_ms"]
    finally:
        LATENCY.reset()
        INFLIGHT.reset()
        ports.db.close()


def test_route_is_frozen_within_turn_when_telemetry_changes():
    ports = SamplePorts()
    LATENCY.reset()
    try:
        cache = {}
        first = _route(ports, _city_plan("2026-08-27"), cfg={"routing_cache": cache})
        assert first["chosen"] == "hive"
        first_score = first["score_ms"]
        key = telemetry_key("hive", first["features"])
        for _ in range(4):
            LATENCY.record("hive", 30000.0, key)
        cached = _route(ports, _city_plan("2026-08-27"), cfg={"routing_cache": cache})
        assert cached["chosen"] == "hive" and cached.get("cached") is True
        assert cached["score_ms"] == first_score
        fresh = _route(ports, _city_plan("2026-08-27"), cfg={"routing_cache": {}})
        assert fresh["chosen"] == "mysql" and fresh["features"]["effective_rows"] >= 5_000_000
    finally:
        LATENCY.reset()
        ports.db.close()


def test_budget_and_inflight_pressure_eliminate_candidates_by_score():
    import time as _time
    ports = SamplePorts()
    LATENCY.reset()
    INFLIGHT.reset()
    try:
        deadline = _time.monotonic() + 5.0
        decision = _route(ports, _city_plan("2026-09-04"), cfg={"deadline": deadline, "routing_cache": {}})
        assert decision["chosen"] == "mysql"
        hive = next(c for c in decision["candidates"] if c["engine"] == "hive")
        assert hive["eligible"] is False and hive["reason_code"] == "over_budget"
        assert hive["budget_fit"] is False
        assert 0 < decision["remaining_budget_ms"] <= 5000

        # On a 12-day scan Hive leads on prior (9152 < 12762); three in-flight
        # Hive reads add 4500ms pressure and genuinely flip the choice to MySQL.
        plan = _city_plan("2026-08-27")
        baseline = _route(ports, plan, cfg={"routing_cache": {}})
        assert baseline["chosen"] == "hive"
        for _ in range(3):
            INFLIGHT.begin("hive")
        decision = _route(ports, _city_plan("2026-08-27"), cfg={"routing_cache": {}})
        assert decision["chosen"] == "mysql"
        hive = next(c for c in decision["candidates"] if c["engine"] == "hive")
        assert hive["inflight"] == 3 and hive["pressure_ms"] == 4500.0
        assert hive["score_ms"] > next(c for c in decision["candidates"]
                                       if c["engine"] == "mysql")["score_ms"]
    finally:
        INFLIGHT.reset()
        LATENCY.reset()
        ports.db.close()


def test_latency_registry_uses_ewma_and_ignores_single_sample():
    registry = LATENCY
    engine = "hive"
    registry.reset(engine)
    try:
        registry.record(engine, 1000.0, "sql")
        assert registry.estimate(engine, "sql") is None
        registry.record(engine, 100.0, "sql")
        assert registry.estimate(engine, "sql") == pytest.approx(730.0)
        assert registry.stats(engine, "sql") == {"samples": 2, "ewma_ms": 730.0}
    finally:
        registry.reset(engine)

def test_cold_hbase_is_priced_honestly_and_prewarm_flips_choice():
    ports = SamplePorts()
    ports.mode = "real"
    LATENCY.reset()
    INFLIGHT.reset()
    try:
        cold, cfg, tools = _verified_point(ports, tables=("dws_panel", "dim_grid"))
        decision = _route(ports, cold, cfg=cfg, tools=tools)
        assert decision["chosen"] == "mysql" and cold["expected_source"] == "mysql"
        hbase = next(c for c in decision["candidates"] if c["engine"] == "hbase")
        mysql = next(c for c in decision["candidates"] if c["engine"] == "mysql")
        assert hbase["connection_state"] == "cold" and hbase["cold_start_source"] == "prior"
        assert hbase["cold_start_ms"] == 1200.0 and hbase["cost_ms"] == pytest.approx(1270.0)
        assert hbase["components"] == {"base_ms": 70.0, "cold_start_ms": 1200.0}
        assert mysql["components"]["join_ms"] == pytest.approx(96.0)
        assert mysql["cost_ms"] == pytest.approx(186.0)
        assert decision["hbase_connection"] == "cold" and decision["hbase_cold_start_ms"] == 1200.0

        # Explicit source still obeys the user even when HBase is cold.
        forced, cfg_forced, tools_forced = _verified_point(ports, tables=("dws_panel", "dim_grid"))
        forced_decision = _route(ports, forced, task={"source_hint": "hbase"},
                                 cfg=cfg_forced, tools=tools_forced)
        assert forced["expected_source"] == "hbase" and forced_decision["mode"] == "explicit"

        # Cold-connect telemetry is recorded separately and calibrates the surcharge.
        for _ in range(2):
            LATENCY.record("hbase", 3000.0, "hbase:connect")
        calibrated, cfg2, tools2 = _verified_point(ports, tables=("dws_panel", "dim_grid"))
        decision2 = _route(ports, calibrated, cfg=cfg2, tools=tools2)
        hbase = next(c for c in decision2["candidates"] if c["engine"] == "hbase")
        assert hbase["cold_start_source"] == "telemetry"
        assert hbase["cold_start_ms"] == pytest.approx(2100.0)
        assert hbase["cost_ms"] == pytest.approx(2170.0) and decision2["chosen"] == "mysql"

        # A prewarmed shared connection removes the cold surcharge on merit.
        _warm_hbase(ports)
        warm, cfg3, tools3 = _verified_point(ports, tables=("dws_panel", "dim_grid"))
        decision3 = _route(ports, warm, cfg=cfg3, tools=tools3)
        assert decision3["chosen"] == "hbase" and warm["expected_source"] == "hbase"
        hbase = next(c for c in decision3["candidates"] if c["engine"] == "hbase")
        assert hbase["connection_state"] == "warm" and hbase["cold_start_ms"] == 0.0
        assert hbase["score_ms"] == 70.0 and decision3["hbase_connection"] == "warm"
    finally:
        LATENCY.reset()
        INFLIGHT.reset()
        ports.db.close()


def test_hbase_tool_records_warm_read_and_cold_connect_separately():
    from app.agents.query.strategies import _execute_tool_with_budget
    from app.agents.settings import AgentSettings

    class FakeHBaseTool:
        async def aexecute(self, params):
            return {"rows": [{"charge_load_kw": 1.0}], "status": "ok", "mode": "real",
                    "engine": "hbase", "elapsed_ms": 3020.0, "read_ms": 20.0, "connect_ms": 3000.0}

    LATENCY.reset()
    try:
        cfg = {
            "settings": AgentSettings(),
            "ports": SimpleNamespace(mode="real", sources=set()),
            "tools": {"hbase_lookup": FakeHBaseTool()},
        }
        asyncio.run(_execute_tool_with_budget(
            "hbase_lookup", {"lookup_type": "street_15min"}, cfg, "测试",
            workload="hbase:street_point",
        ))
        assert LATENCY.stats("hbase", "hbase:street_point")["ewma_ms"] == 20.0
        assert LATENCY.stats("hbase", "hbase:street_point")["samples"] == 1
        assert LATENCY.stats("hbase", "hbase:connect")["ewma_ms"] == 3000.0
        assert LATENCY.stats("hbase", "hbase:connect")["samples"] == 1
    finally:
        LATENCY.reset()
