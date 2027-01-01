"""User-facing thought chain, reasoning capture and pre-selection score transparency."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from app.agents.conversation.model import DECISION, Decisions
from app.agents.local_ports import SamplePorts
from app.agents.query.routing import route
from app.agents.query.strategies import bind_route
from app.agents.runtime.execution import Budget
from app.agents.tools import SQL_TOOL_NAME, build_default_tool_registry
from app.schemas.chat import ChatTurnData, Progress

from .test_reconciliation import _real_select
from .test_goal_integrity import ask, proposal, scripted


def _budget() -> SimpleNamespace:
    return SimpleNamespace(reserve_model=lambda main: True, deadline=time.monotonic() + 20)


def _fake_client(responses: list):
    queue = list(responses)

    async def create(**kwargs):
        return queue.pop(0)

    return SimpleNamespace(
        is_configured=True,
        model="deepseek-v4.1-flash",
        timeout_sec=5,
        base_url="https://example.invalid/v1",
        get_async_client=lambda: SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        ),
    )


@pytest.mark.anyio
async def test_decisions_captures_native_tool_thought_and_reasoning_without_leaking_arguments():
    args = {
        "objective": "查询9月1日全市车流量",
        "thought": "用户只问9月1日全市车流量，委派一次历史数据查询。",
        "source": {"required": ["mysql"]},
    }
    resp = SimpleNamespace(
        choices=[SimpleNamespace(
            finish_reason="tool_calls",
            message=SimpleNamespace(
                tool_calls=[SimpleNamespace(function=SimpleNamespace(
                    name="query_data", arguments=json.dumps(args, ensure_ascii=False),
                ))],
                reasoning_content="先识别时间与指标，再委派数据查询。",
                content="",
            ),
        )],
        usage=SimpleNamespace(total_tokens=100),
    )
    client = _fake_client([resp])
    dec = Decisions(SimpleNamespace(decide=None, llm_client=client), _budget())
    seen = []
    dec.on_thought = lambda purpose, text, source, tool=None: seen.append((purpose, source, tool, text))

    out = await dec("sys", {"question": "9月1日全市车流量"}, "main")
    DECISION.validate_python(out)
    assert out["action"] == "call"
    call_args = out["calls"][0]["arguments"]
    assert "thought" not in call_args
    assert call_args["source"] == {"required": "mysql"}
    assert ("main", "reasoning", None, "先识别时间与指标，再委派数据查询。") in seen
    assert any(s[1] == "model" and s[2] == "query_data" and "委派一次历史数据查询" in s[3] for s in seen)


@pytest.mark.anyio
async def test_decisions_json_plan_thought_is_stripped_for_strict_plan_validation():
    resp = SimpleNamespace(
        choices=[SimpleNamespace(
            finish_reason="stop",
            message=SimpleNamespace(
                content=json.dumps({
                    "tool": "query_standard_metric",
                    "arguments": {"metric": "veh_count"},
                    "thought": "车流量总和与峰谷同属 veh_count，合并统计项一次提交。",
                }, ensure_ascii=False),
                reasoning_content=None,
            ),
        )],
        usage=SimpleNamespace(total_tokens=60),
    )
    client = _fake_client([resp])
    dec = Decisions(SimpleNamespace(decide=None, llm_client=client), _budget())
    seen = []
    dec.on_thought = lambda purpose, text, source, tool=None: seen.append((purpose, source, text))

    out = await dec("sys", {"objective": "车流量"}, "data_plan")
    assert set(out) == {"tool", "arguments"}
    assert seen == [("data_plan", "model", "车流量总和与峰谷同属 veh_count，合并统计项一次提交。")]


def _sql_plan() -> dict:
    return {
        "strategy": "semantic", "tool_name": SQL_TOOL_NAME, "goal": "aggregate",
        "expected_source": "auto", "params": {}, "sql": "SELECT 1", "display_sql": "SELECT 1",
        "scope": {}, "window": {"date_range": ["2026-09-01", "2026-09-04"]},
        "semantic_summary": {
            "tables": ["dws_panel"],
            "query_spec": {"metric": "veh_count", "intent": "aggregate", "group_by": [],
                           "date_range": ["2026-09-01", "2026-09-04"]},
            "filters": {"date_range": ["2026-09-01", "2026-09-04"]},
        },
    }


def test_route_candidates_always_include_hbase_and_explicit_source_never_falls_back():
    ports = SamplePorts()
    ports.mode = "real"
    try:
        manifest = SimpleNamespace(status=lambda *a, **k: "verified")
        budget = SimpleNamespace(
            policy=SimpleNamespace(sources=frozenset({"mysql", "hive", "hbase"}), tables=frozenset({"dws_panel"})),
            coverage=manifest, routing_cache={}, deadline=None,
        )
        tools = build_default_tool_registry(ports)

        plan = _sql_plan()
        route(plan, {"source_hint": "auto"}, {"ports": ports, "tools": tools, "budget": budget}, tools)
        decision = plan["route_decision"]
        by_engine = {c["engine"]: c for c in decision["candidates"]}
        assert set(by_engine) == {"mysql", "hive", "hbase"}
        assert by_engine["mysql"]["score_ms"] is not None
        assert by_engine["hive"]["score_ms"] is not None
        assert by_engine["hbase"]["eligible"] is False
        assert by_engine["hbase"]["reason_code"] == "shape_unsupported"
        assert by_engine["hbase"]["reason"]

        # Explicit MySQL whose coverage is uncovered must fail rather than fall back to Hive.
        budget.coverage = SimpleNamespace(
            status=lambda engine, *a, **k: "uncovered" if engine == "mysql" else "verified"
        )
        strict_plan = _sql_plan()
        strict_cfg = {
            "ports": ports, "tools": tools, "budget": budget,
            "allowed_tables": {"dws_panel"},
        }
        bind_route(strict_plan, {"source_hint": "mysql", "required_source": "mysql"}, strict_cfg)
        assert strict_plan.get("error") and strict_plan.get("params") == {}
        strict_plan2 = _sql_plan()
        with pytest.raises((LookupError, ValueError)):
            route(strict_plan2, {"source_hint": "mysql", "required_source": "mysql"},
                  {"ports": ports, "tools": tools, "budget": budget}, tools)
    finally:
        ports.db.close()


@pytest.mark.anyio
async def test_turn_trace_has_thoughts_routes_observes_and_roundtrips(monkeypatch):
    sample = SamplePorts()
    monkeypatch.setattr(
        Budget, "coverage",
        SimpleNamespace(status=lambda *a, **kw: "verified", batch=lambda *a: "same"),
        raising=False,
    )
    monkeypatch.setattr(sample, "mode", "real")
    monkeypatch.setattr(sample, "select", _real_select(sample))
    try:
        result = await _run_turn(sample)
    finally:
        sample.db.close()


async def _run_turn(ports):
    question = "对账9月1日到9月4日全市车流量总和、最高与最低时段"
    plan = {
        "tool": "query_standard_metric",
        "arguments": {
            "metric": "veh_count", "stats": ["sum", "argmax", "argmin"],
            "date_range": ["2026-09-01", "2026-09-04"], "group_by": ["date", "slot"],
        },
        "thought": "同一指标三个统计项合并一次提交，减少扫描。",
    }
    main_call = proposal("query_data", question)
    main_call["thought"] = "用户明确要求对账，需保留双库来源并行核对。"
    result = await ask(scripted(ports, main_call, plan=plan), question)

    assert result.status == "answered"
    assert result.usage.reads == 2  # tracing never adds physical reads
    kinds = [p.kind for p in result.progress]
    assert "thought" in kinds and "route" in kinds and "observe" in kinds and "tool" in kinds and "plan" in kinds

    model_thoughts = [p for p in result.progress if p.kind == "thought" and p.thought_source == "model"]
    assert any("保留双库来源" in p.thought for p in model_thoughts)
    assert any("合并一次提交" in p.thought for p in model_thoughts)

    route_steps = [p for p in result.progress if p.kind == "route"]
    assert route_steps and not any(p.routes[0].get("cached") for p in route_steps)
    for step in route_steps:
        assert len(step.routes) == 1
        assert {c["engine"] for c in step.routes[0]["candidates"]} == {"mysql", "hive", "hbase"}

    tool_step = next(p for p in result.progress if p.kind == "tool")
    assert tool_step.meta.get("arguments") or tool_step.meta.get("tool")
    assert tool_step.meta.get("outcomes")
    child_steps = [p for p in result.progress if p.meta.get("parent_call_id")]
    assert any(p.meta["parent_call_id"] == tool_step.call_id for p in child_steps)

    # Persisted result_json round-trip preserves every trace field.
    reloaded = ChatTurnData.model_validate(json.loads(json.dumps(result.model_dump(mode="json"))))
    assert [p.model_dump() for p in reloaded.progress] == [p.model_dump() for p in result.progress]
    assert "engine" not in Progress.model_fields
