"""Lightweight hybrid routing kernel: authority, proof, cost, telemetry and audit."""
from __future__ import annotations

import asyncio
import pytest
from types import SimpleNamespace
from unittest.mock import Mock

from app.agents.local_ports import DAY, SamplePorts
from app.agents.query.routing import INFLIGHT, LATENCY, route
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


def _route(ports, plan, task=None, *, cfg=None, tools=None, monkeypatch=None):
    registry = tools or build_default_tool_registry(ports)
    config = {"ports": ports, "tools": registry}
    if cfg:
        config.update(cfg)
    route(plan, task or {"source_hint": "auto"}, config, registry)
    return plan["route_decision"]


def test_narrow_history_uses_mysql_while_large_multiday_scan_uses_hive():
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

        city_filters = {"date_range": ["2026-09-02", DAY]}
        large = _plan(
            goal="aggregate", tables=("dws_panel",),
            spec={"metric": "charge_load_kw", "intent": "time", "group_by": ["date", "slot"],
                  "date_range": city_filters["date_range"]},
            window={"date_range": city_filters["date_range"]}, filters=city_filters,
        )
        decision = _route(ports, large)
        assert large["expected_source"] == "hive" and large["params"]["engine"] == "hive"
        assert decision["chosen"] == "hive" and decision["mode"] == "cost"
        assert decision["features"]["days"] == 6 and decision["features"]["scope_level"] == "city"
        assert decision["features"]["estimated_rows"] >= 2_000_000
        costs = {c["engine"]: c["cost_ms"] for c in decision["candidates"] if c.get("eligible")}
        assert costs["hive"] < costs["mysql"]
    finally:
        ports.db.close()


def test_single_day_city_scan_still_uses_mysql():
    ports = SamplePorts()
    try:
        filters = {"date": DAY}
        plan = _plan(
            spec={"metric": "charge_load_kw", "intent": "time", "group_by": ["slot"], "date": DAY},
            window={"date": DAY}, filters=filters,
        )
        decision = _route(ports, plan)
        assert plan["expected_source"] == "mysql"
        costs = {c["engine"]: c["cost_ms"] for c in decision["candidates"] if c.get("eligible")}
        assert costs["mysql"] < costs["hive"]
        assert decision["features"]["days"] == 1 and decision["features"]["slots"] == 96
    finally:
        ports.db.close()


def test_explicit_preferred_and_excluded_constraints_override_cost():
    ports = SamplePorts()
    try:
        filters = {"date_range": ["2026-09-02", DAY]}
        def large():
            return _plan(
                spec={"metric": "charge_load_kw", "intent": "time", "group_by": ["date", "slot"],
                      "date_range": filters["date_range"]},
                window={"date_range": filters["date_range"]}, filters=filters,
            )
        plan = large()
        decision = _route(ports, plan, {"source_hint": "auto", "required_source": "mysql"})
        assert plan["expected_source"] == "mysql" and decision["mode"] == "explicit"
        assert decision["reason_code"] == "explicit_source"

        plan = large()
        decision = _route(ports, plan, {"source_hint": "auto", "preferred_source": "mysql"})
        assert plan["expected_source"] == "mysql" and decision["mode"] == "preferred"
        assert decision["reason_code"] == "preferred_source"

        plan = large()
        decision = _route(ports, plan, {"source_hint": "auto", "exclude_sources": ["mysql"]})
        assert plan["expected_source"] == "hive" and decision["chosen"] == "hive"
        assert any(c["engine"] == "mysql" and not c.get("eligible") and c["reason_code"] == "not_allowed"
                   for c in decision["candidates"])

        narrow = _plan(goal="history", tables=("dws_panel",), spec={"metric": "charge_load_kw",
                      "intent": "aggregate", "group_by": [], "date": DAY}, window={"date": DAY})
        decision = _route(ports, narrow, {"source_hint": "auto", "required_source": "hive"})
        assert narrow["expected_source"] == "hive" and decision["mode"] == "explicit"
    finally:
        ports.db.close()


def test_verified_point_prefers_hbase_and_explains_route():
    ports = SamplePorts()
    ports.mode = "real"
    try:
        tools = build_default_tool_registry(ports)
        tools["hbase_lookup"].source_status = Mock(return_value="ready")
        spec = {"metric": "charge_load_kw", "intent": "aggregate", "group_by": [],
                "grid_id": "100_122", "date": "2026-09-07", "slot": 79}
        plan = _plan(tables=("dws_panel",), spec=spec, window={"date": "2026-09-07", "slot": 79},
                     scope={"grid_id": "100_122"}, filters={"grid_id": "100_122", "date": "2026-09-07", "slot": 79})
        decision = _route(ports, plan, cfg={"budget": SimpleNamespace(coverage=SimpleNamespace(
            status=lambda *a, **k: "verified"))}, tools=tools)
        assert plan["expected_source"] == "hbase" and plan["tool_name"] == "hbase_lookup"
        assert decision["chosen"] == "hbase" and decision["mode"] == "cost"
        assert decision["features"]["point_kind"] == "grid_15min"

        plan2 = _plan(tables=("dws_panel",), spec=spec, window={"date": "2026-09-07", "slot": 79},
                      scope={"grid_id": "100_122"}, filters={"grid_id": "100_122", "date": "2026-09-07", "slot": 79})
        decision = _route(ports, plan2, cfg={"budget": SimpleNamespace(coverage=SimpleNamespace(
            status=lambda *a, **k: "unknown"))}, tools=tools)
        assert plan2["expected_source"] == "mysql" and decision["chosen"] == "mysql"
    finally:
        ports.db.close()


def test_recent_real_latency_telemetry_can_shift_cost_choice():
    ports = SamplePorts()
    LATENCY.reset()
    try:
        filters = {"date_range": ["2026-09-05", DAY]}
        def plan():
            return _plan(spec={"metric": "charge_load_kw", "intent": "time", "group_by": ["date", "slot"],
                               "date_range": filters["date_range"]},
                         window={"date_range": filters["date_range"]}, filters=filters)
        static = _route(ports, plan())
        assert static["chosen"] == "mysql"
        for _ in range(2):
            LATENCY.record("hive", 400.0, "sql")
        decision = _route(ports, plan())
        assert decision["chosen"] == "hive" and decision["mode"] == "cost"
        hive = next(c for c in decision["candidates"] if c["engine"] == "hive")
        assert hive["observed_ms"] == 400.0 and hive["cost_ms"] < static["cost_ms"]
    finally:
        LATENCY.reset()
        ports.db.close()


def test_route_decision_is_attached_to_executed_evidence():
    from app.agents.query.executor import QueryExecutor
    ports = SamplePorts()
    try:
        task = {"question": "全市充电桩有多少", "action": "query_standard_metric",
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
        assert ("hbase", "street_15min", {"date": DAY, "date_range": None, "grid_id": None}) in seen
        assert any(c["engine"] == "hbase" and c["lookup"] == "street_point" for c in decision["candidates"])
    finally:
        ports.db.close()


def test_route_is_frozen_within_turn_when_telemetry_changes():
    ports = SamplePorts()
    LATENCY.reset()
    try:
        filters = {"date_range": ["2026-09-01", DAY]}
        def plan():
            return _plan(spec={"metric": "veh_count", "intent": "time", "group_by": ["date", "slot"],
                               "date_range": filters["date_range"]},
                         window={"date_range": filters["date_range"]}, filters=filters)
        cache = {}
        first = _route(ports, plan(), cfg={"routing_cache": cache})
        assert first["chosen"] == "hive"
        first_score = first["score_ms"]
        for _ in range(4):
            LATENCY.record("hive", 30000.0, "sql")
        cached = _route(ports, plan(), cfg={"routing_cache": cache})
        assert cached["chosen"] == "hive" and cached.get("cached") is True
        assert cached["score_ms"] == first_score
        fresh = _route(ports, plan(), cfg={"routing_cache": {}})
        assert fresh["chosen"] == "mysql" and fresh["features"]["effective_rows"] >= 2_000_000
    finally:
        LATENCY.reset()
        ports.db.close()


def test_budget_and_inflight_pressure_eliminate_over_budget_candidate():
    import time as _time
    ports = SamplePorts()
    LATENCY.reset()
    INFLIGHT.reset()
    try:
        filters = {"date_range": ["2026-09-04", DAY]}  # 4 days, 1.92M rows, below Hive bias threshold
        def plan():
            return _plan(spec={"metric": "charge_load_kw", "intent": "time", "group_by": ["date", "slot"],
                               "date_range": filters["date_range"]},
                         window={"date_range": filters["date_range"]}, filters=filters)
        deadline = _time.monotonic() + 5.0
        decision = _route(ports, plan(), cfg={"deadline": deadline, "routing_cache": {}})
        assert decision["chosen"] == "mysql"
        hive = next(c for c in decision["candidates"] if c["engine"] == "hive")
        assert hive["eligible"] is False and hive["reason_code"] == "over_budget"
        assert hive["budget_fit"] is False
        assert 0 < decision["remaining_budget_ms"] <= 5000

        # Without budget pressure, two in-flight Hive reads add enough queue
        # pressure to make MySQL preferable.
        filters["date_range"] = ["2026-09-02", DAY]  # 6 days, large scan
        INFLIGHT.begin("hive")
        INFLIGHT.begin("hive")
        decision = _route(ports, plan(), cfg={"routing_cache": {}})
        assert decision["chosen"] == "mysql"
        hive = next(c for c in decision["candidates"] if c["engine"] == "hive")
        assert hive["inflight"] == 2 and hive["pressure_ms"] == 3000.0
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


def test_large_offline_scan_keeps_hive_under_warm_telemetry():
    ports = SamplePorts()
    LATENCY.reset()
    try:
        filters = {"date_range": ["2026-09-01", DAY]}
        def plan():
            return _plan(spec={"metric": "veh_count", "intent": "time", "group_by": ["date", "slot"],
                               "date_range": filters["date_range"]},
                         window={"date_range": filters["date_range"]}, filters=filters)
        for value in (8000.0, 7800.0):
            LATENCY.record("hive", value, "sql")
        for value in (3519.0, 3519.0):
            LATENCY.record("mysql", value, "sql")
        decision = _route(ports, plan())
        assert decision["chosen"] == "hive"
        hive = next(c for c in decision["candidates"] if c["engine"] == "hive")
        mysql = next(c for c in decision["candidates"] if c["engine"] == "mysql")
        assert hive["preference_ms"] == -2000.0 and hive["observed_ms"] > 0
        assert mysql["observed_ms"] > 0
        assert hive["score_ms"] < mysql["score_ms"]
    finally:
        LATENCY.reset()
        ports.db.close()
