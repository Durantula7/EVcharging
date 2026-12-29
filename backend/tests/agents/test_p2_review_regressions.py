"""Regression coverage for engine labels, full-day KPIs, compound questions, fact gate and model failures."""

from __future__ import annotations

import asyncio
import json
import re
import time
from unittest.mock import AsyncMock, patch

import pytest

from app.agents.graph.context import (
    ConversationFrame,
    PendingOffer,
    QueryFrame,
    extra_requirements,
    resolve_turn,
)
from app.agents.graph.nodes.understand import MAIN_PLAN_SYSTEM_PROMPT, main_plan_node
from app.agents.graph.nodes.verify import checked_reply, grounded_answer
from app.agents.graph.planning import fallback_plan, normalize_metric_key, validate_dag
from app.agents.lexicon import extract_slots
from app.agents.llm import LLMClient, turn_usage
from app.agents.local_ports import SamplePorts
from app.agents.orchestrator import AgentOrchestrator, ChatTurnRequest
from app.agents.query.conditions import apply_conditions, reconcile
from app.agents.semantic.parser import parse_rule_based
from app.agents.settings import AgentSettings

COMPOUND_Q = "2026-09-07 全市车流量的总量与最高/最低时段"


def _offline_agent() -> AgentOrchestrator:
    return AgentOrchestrator(
        ports=SamplePorts(),
        llm_client=LLMClient(enabled=False),
        settings=AgentSettings(llm_enabled=False, _env_file=None),
    )


def test_offline_compound_question_splits_three_single_intent_tasks_and_answers():
    response = asyncio.run(_offline_agent().handle_turn(
        ChatTurnRequest(session_id="compound-off", message=COMPOUND_Q)
    ))
    data = response.data.model_dump()
    assert data["status"] == "answered"
    assert [t["task_id"] for t in data["plan"]] == ["Q1", "Q2", "Q3"]
    assert all(t["status"] == "ok" for t in data["plan"])
    assert len(data["outputs"]) == 3
    answers = " ".join(o["answer"] for o in data["outputs"])
    assert "171,360" in answers
    assert "最高的是" in answers and "最低的是" in answers
    assert data["answer"].count("最高的是") >= 1 and data["answer"].count("最低的是") >= 1

    aggregate = next(o for o in data["outputs"] if (o.get("facts") or {}).get("intent") == "aggregate")
    assert aggregate["facts"]["single_value"] == 171360
    assert aggregate["facts"]["complete_day"] is False
    rankings = [o for o in data["outputs"] if (o.get("facts") or {}).get("intent") == "ranking"]
    assert {o["facts"]["order_direction"] for o in rankings} == {"DESC", "ASC"}
    assert all(o["facts"]["order_top_n"] == 1 for o in rankings)
    assert all("peak_slot" not in o["facts"] and "avg_value" not in o["facts"] for o in rankings)
    assert all(o["chart_type"] != "line" for o in rankings)

    # Tool name is hive_query, but execution receipts say mysql and steps must match.
    assert all(t.get("engine") == "mysql" for t in data["trace"])
    query_steps = [s for s in data["steps"] if s.get("stage") == "query" and s.get("task_id")]
    assert query_steps and all(s.get("engine") == "mysql" for s in query_steps)
    assert all(any("mysql" in tag for tag in s.get("tags") or []) for s in query_steps)
    assert not any("Hive" in str(s.get("tags")) for s in query_steps)


def test_online_compound_plan_executes_three_tasks_and_ignores_rewrite_fidelity_false_positive():
    plan = {
        "action": "execute",
        "return_direct": True,
        "tasks": [
            {"task_id": "Q1", "role": "query", "title": "总量", "output_id": "total",
             "question": "2026-09-07 全市车流量的总量是多少？",
             "query_spec": {"metric": "veh_count", "date": "2026-09-07", "intent": "aggregate"}},
            {"task_id": "Q2", "role": "query", "title": "最高时段", "output_id": "highest",
             "question": "2026-09-07 全市车流量最高的时段是哪个？",
             "query_spec": {"metric": "veh_count", "date": "2026-09-07", "intent": "ranking",
                            "group_by": ["slot"], "direction": "DESC", "top_n": 1}},
            {"task_id": "Q3", "role": "query", "title": "最低时段", "output_id": "lowest",
             "question": "2026-09-07 全市车流量最低的时段是哪个？",
             "query_spec": {"metric": "veh_count", "date": "2026-09-07", "intent": "ranking",
                            "group_by": ["slot"], "direction": "ASC", "top_n": 1}},
        ],
    }
    agent = AgentOrchestrator(
        ports=SamplePorts(),
        llm_client=LLMClient(enabled=True, api_key="local-test", model="test"),
        settings=AgentSettings(llm_enabled=False, _env_file=None),
    )

    async def run():
        with patch("app.agents.graph.nodes.understand.generate_json", AsyncMock(return_value=plan)):
            return await agent.handle_turn(ChatTurnRequest(session_id="compound-on", message=COMPOUND_Q))

    data = asyncio.run(run()).data.model_dump()
    assert data["status"] == "answered"
    assert [o["output_id"] for o in data["outputs"]] == ["total", "highest", "lowest"]
    assert all(o["status"] == "ok" for o in data["outputs"])
    assert {o["facts"]["order_direction"] for o in data["outputs"][1:]} == {"DESC", "ASC"}
    assert data["outputs"][0]["facts"]["intent"] == "aggregate"
    assert "171,360" in data["outputs"][0]["answer"]
    assert "最高的是" in data["outputs"][1]["answer"]
    assert "最低的是" in data["outputs"][2]["answer"]


def test_map_spec_is_only_emitted_for_matching_spatial_results():
    from app.agents.graph.report import _build_map_spec

    # Screenshot 1: range average load ratio -> no single-day map fallback.
    assert _build_map_spec(
        ev={"expected_source": "mysql", "scope": {"district": "杨浦区"}},
        conditions={"date_range": ["2026-09-01", "2026-09-07"], "metric": "load_ratio",
                    "intent": "aggregate", "group_by": ["district"]},
        window={"date_range": ["2026-09-01", "2026-09-07"]},
        rows=[{"district": "杨浦区", "load_ratio": 0.0308}],
        query_method="semantic", metric_hint="load_ratio",
    ) is None
    # Screenshot 2: range threshold grid count -> no unrelated energy map.
    assert _build_map_spec(
        ev={"expected_source": "mysql", "scope": {}},
        conditions={"date_range": ["2026-09-01", "2026-09-07"], "metric": "load_ratio",
                    "intent": "filter", "threshold": 0.01, "op": ">", "count_of": "grid_id"},
        window={"date_range": ["2026-09-01", "2026-09-07"]},
        rows=[{"grid_count": 2560}],
        query_method="semantic", metric_hint="grid_count",
    ) is None
    # Non-spatial scalar aggregate and time-only slot ranking -> no map.
    for conditions, rows, window, metric in (
        ({"date": "2026-09-07", "metric": "veh_count", "intent": "aggregate"},
         [{"veh_count": 20761632}], {"date": "2026-09-07"}, "veh_count"),
        ({"date": "2026-09-07", "metric": "veh_count", "intent": "ranking",
          "group_by": ["slot"], "direction": "DESC", "top_n": 1},
         [{"slot": 72, "veh_count": 412834}], {"date": "2026-09-07"}, "veh_count"),
    ):
        assert _build_map_spec(
            ev={"expected_source": "mysql", "scope": {}}, conditions=conditions,
            window=window, rows=rows, query_method="semantic", metric_hint=metric,
        ) is None

    # Single-day spatial street ranking -> exact map.
    street_map = _build_map_spec(
        ev={"expected_source": "mysql", "scope": {"district": "浦东新区"}},
        conditions={"date": "2026-09-07", "metric": "energy_kwh", "intent": "ranking",
                    "group_by": ["district", "street"], "direction": "DESC", "top_n": 5},
        window={"date": "2026-09-07"},
        rows=[{"district": "浦东新区", "street": "张江镇", "energy_kwh": 1},
              {"district": "浦东新区", "street": "康桥镇", "energy_kwh": 2}],
        query_method="semantic", metric_hint="energy_kwh",
    )
    assert street_map == {
        "page": "history", "date": "2026-09-07", "slot": 0, "metric": "energy_kwh",
        "mode": "grid", "focus": "浦东新区", "street": None, "grid_id": None,
    }
    # Single grid lookup -> exact grid and metric/date.
    grid_map = _build_map_spec(
        ev={"expected_source": "hbase", "scope": {"grid_id": "125_120"}},
        conditions={"date": "2026-09-07"},
        window={"date": "2026-09-07"},
        rows=[{"grid_id": "125_120", "district": "杨浦区", "avg_charge_load_kw": 100.0}],
        query_method="tool_lookup", metric_hint="avg_charge_load_kw",
    )
    assert grid_map and grid_map["grid_id"] == "125_120" and grid_map["focus"] == "杨浦区"
    assert grid_map["metric"] == "avg_charge_load_kw" and grid_map["date"] == "2026-09-07"

    # Range spatial ranking -> aggregate range map bound to the same date window.
    range_street_map = _build_map_spec(
        ev={"expected_source": "mysql", "scope": {}},
        conditions={"date_range": ["2026-09-01", "2026-09-07"], "metric": "energy_kwh",
                    "intent": "ranking", "group_by": ["district", "street"],
                    "direction": "DESC", "top_n": 10},
        window={"date_range": ["2026-09-01", "2026-09-07"]},
        rows=[{"district": "普陀区", "street": "桃浦镇", "energy_kwh": 495763.02},
              {"district": "杨浦区", "street": "长海路街道", "energy_kwh": 466909.95}],
        query_method="semantic", metric_hint="energy_kwh",
    )
    assert range_street_map == {
        "page": "history", "date": "2026-09-07",
        "date_range": ["2026-09-01", "2026-09-07"],
        "slot": 0, "metric": "energy_kwh", "mode": "grid",
        "focus": None, "street": None, "grid_id": None,
    }
    # Range slot ranking remains hidden (range heatmaps only cover daily metrics).
    assert _build_map_spec(
        ev={"expected_source": "mysql", "scope": {}},
        conditions={"date_range": ["2026-09-01", "2026-09-07"], "metric": "charge_load_kw",
                    "intent": "ranking", "group_by": ["district", "street"], "slot": 73},
        window={"date_range": ["2026-09-01", "2026-09-07"]},
        rows=[{"district": "普陀区", "street": "桃浦镇", "charge_load_kw": 1},
              {"district": "杨浦区", "street": "长海路街道", "charge_load_kw": 2}],
        query_method="semantic", metric_hint="charge_load_kw",
    ) is None


def test_fixed_anchor_history_comparison_skips_latest_and_stale_llm_plan():
    question = "长海路街道 2026-09-07 18:00 的充电负荷比前 5 天同期偏高还是偏低？"
    fixed = resolve_turn(question, {}, {})
    assert fixed.kind == "comparison" and fixed.deterministic
    assert fixed.frame.anchor_mode == "fixed" and fixed.frame.historical is True
    fixed3 = resolve_turn("杨浦区 2026-09-07 18:00 的负荷比前 3 天同期高还是低？", {}, {})
    assert fixed3.frame.anchor_mode == "fixed" and fixed3.frame.days == 3
    latest = resolve_turn("长海路街道最新负荷比前五天同期怎样？", {}, {})
    assert latest.frame.anchor_mode == "latest_window" and latest.frame.historical is False
    plain = resolve_turn("长海路街道 2026-09-07 的充电量是多少？", {}, {})
    assert plain.frame.comparison is False and not plain.deterministic

    stale_llm_plan = {
        "action": "execute",
        "tasks": [
            {"task_id": "A", "role": "query", "goal": "latest",
             "question": "长海路街道最新完整窗口充电负荷", "source_hint": "realtime"},
            {"task_id": "B", "role": "query", "goal": "history",
             "question": "长海路街道前5天同期充电负荷", "depends_on": ["A"]},
            {"task_id": "C", "role": "analysis", "operator_id": "period_compare",
             "question": "比较", "depends_on": ["A", "B"]},
        ],
    }
    state = {"message": question, "memory": {}, "context": {}}
    model = LLMClient(enabled=True, api_key="local-test", model="test")
    with patch("app.agents.graph.nodes.understand.generate_json",
               AsyncMock(return_value=stale_llm_plan)) as llm:
        result = asyncio.run(main_plan_node(state, {"configurable": {"llm_client": model}}))
    llm.assert_not_awaited()
    assert result["action"] == "execute"
    tasks = result["tasks"]
    assert [t["task_id"] for t in tasks] == ["B", "D"]
    history_task = tasks[0]
    assert history_task["role"] == "query" and history_task["goal"] == "history"
    assert history_task["window_ref"] == {
        "date": "2026-09-07", "slot": 73, "timezone": "Asia/Shanghai",
    }
    assert history_task["extra_params"]["scope"] == {"district": "杨浦区", "street": "长海路街道"}
    assert history_task["extra_params"]["days"] == 5
    assert history_task["extra_params"]["metric"] == "charge_load_kw"
    assert history_task["source_hint"] == "auto"
    analysis = tasks[1]
    assert analysis["role"] == "analysis" and analysis["operator_id"] == "period_compare"
    assert analysis["depends_on"] == ["B"]
    assert analysis["params"]["days"] == 5
    assert "2026-09-07" in history_task["question"] and "第 73 时段" in history_task["question"]
    assert all(t.get("goal") != "latest" for t in tasks)
    assert result["active_state"]["historical"] is True
    assert result["active_state"]["slot"] == 73
    assert result["active_state"]["days"] == 5
    assert result["model_error"] == ""


def test_latest_window_comparison_executes_fresh_latest_history_and_analysis():
    question = "长海路街道最新负荷比前五天同期怎样？"
    fresh_compare = resolve_turn(question, {}, {})
    assert fresh_compare.kind == "comparison" and fresh_compare.frame.anchor_mode == "latest_window"
    assert resolve_turn("长海路街道 2026-09-07 18:00 的充电负荷比前 5 天同期偏高还是偏低？", {}, {}).frame.anchor_mode == "fixed"
    assert resolve_turn("长海路街道最新负荷是多少？", {}, {}).frame.comparison is False
    active = {
        "district": "杨浦区", "street": "长海路街道", "data_date": "2026-09-07",
        "slot": 73, "metric": "charge_load_kw", "days": 5, "historical": True,
        "last_kind": "period_compare",
    }
    memory = {
        "active_state": active,
        "messages": [{"user": "长海路街道 2026-09-07 18:00 的充电负荷比前 5 天同期偏高还是偏低？",
                      "assistant": "上一轮结果里，长海路街道 18:00 为 4,777 kW，下降 13.56%。"}],
        "evidence_index": [],
    }
    stale_reply = {"action": "direct", "direct_reply": "上一轮结果里已给出，无需再查：下降 13.56%。"}
    model = LLMClient(enabled=True, api_key="local-test", model="test")
    with patch("app.agents.graph.nodes.understand.generate_json",
               AsyncMock(return_value=stale_reply)) as llm:
        result = asyncio.run(main_plan_node(
            {"message": question, "memory": memory, "context": {}},
            {"configurable": {"llm_client": model}},
        ))
    llm.assert_not_awaited()
    assert result["action"] == "execute" and result["direct_reply"] == ""
    tasks = {t["task_id"]: t for t in result["tasks"]}
    assert set(tasks) == {"A", "B", "D"}
    latest = tasks["A"]
    history = tasks["B"]
    analysis = tasks["D"]
    assert latest["goal"] == "latest" and latest["source_hint"] == "realtime"
    assert latest["extra_params"]["scope"] == {"district": "杨浦区", "street": "长海路街道"}
    assert latest["extra_params"]["metric"] == "charge_load_kw"
    assert history["goal"] == "history" and history["depends_on"] == ["A"]
    assert history["extra_params"]["days"] == 5
    assert analysis["operator_id"] == "period_compare"
    assert analysis["depends_on"] == ["A", "B"]
    assert analysis["params"] == {"common_only": False, "days": 5, "metric": "charge_load_kw"}
    assert result["active_state"]["historical"] is False
    assert result["active_state"]["last_kind"] == "period_compare"


def test_short_affirmation_after_fixed_sample_offer_recomputes_common_grids():
    question = "需要"
    active = {
        "district": "杨浦区", "street": "长海路街道", "data_date": "2026-09-07",
        "slot": 73, "metric": "charge_load_kw", "days": 5, "historical": True,
        "last_kind": "period_compare",
    }
    offer_frame = QueryFrame(
        metric="charge_load_kw", scope={"district": "杨浦区", "street": "长海路街道"},
        data_date="2026-09-07", slot=73, days=5, anchor_mode="fixed",
        comparison=True, common_only=True, historical=True, plan_kind="comparison",
    )
    conv = ConversationFrame.from_active_state(active)
    conv.pending_offer = PendingOffer(
        kind="common_grid_recompute", frame=offer_frame, turn_id="prev-turn",
        prompt="可按固定样本（共同网格）口径重算，是否继续？",
    )
    memory = {
        "active_state": conv.to_active_state(),
        "messages": [
            {"user": "长海路街道 2026-09-07 18:00 的充电负荷比前 5 天同期偏高还是偏低？",
             "assistant": "上一轮结果里，长海路街道 18:00 为 4,777 kW，比前 5 天同期均值下降 13.56%。"},
            {"user": "长海路街道最新负荷比前五天同期怎样？",
             "assistant": "上一轮对比中各日有效网格数不同，可按固定样本口径重算。"},
        ],
        "evidence_index": [],
    }
    assert resolve_turn(question, memory, {}).deterministic is True
    wrong_llm_plan = {
        "action": "execute",
        "tasks": [{
            "task_id": "Q1", "role": "query", "question": "上海市总共有多少根充电桩",
            "query_spec": {"metric": "pile_count", "intent": "aggregate"},
        }],
    }
    model = LLMClient(enabled=True, api_key="local-test", model="test")
    with patch("app.agents.graph.nodes.understand.generate_json",
               AsyncMock(return_value=wrong_llm_plan)) as llm:
        result = asyncio.run(main_plan_node(
            {"message": question, "memory": memory, "context": {}},
            {"configurable": {"llm_client": model}},
        ))
    llm.assert_not_awaited()
    assert result["action"] == "execute"
    tasks = {t["task_id"]: t for t in result["tasks"]}
    assert set(tasks) == {"B", "G", "D"}
    assert tasks["B"]["goal"] == "history"
    assert tasks["B"]["window_ref"] == {
        "date": "2026-09-07", "slot": 73, "timezone": "Asia/Shanghai",
    }
    assert tasks["B"]["extra_params"]["scope"] == {"district": "杨浦区", "street": "长海路街道"}
    assert tasks["B"]["extra_params"]["days"] == 5
    assert tasks["G"]["goal"] == "details" and tasks["G"]["depends_on"] == ["B"]
    assert tasks["D"]["operator_id"] == "period_compare"
    assert tasks["D"]["params"]["common_only"] is True
    assert tasks["D"]["depends_on"] == ["B", "G"]
    assert all("充电桩" not in str(t.get("question", "")) for t in tasks.values())


def test_pure_scope_followup_inherits_latest_turn_and_never_reuses_stale_topic():
    active = {
        "district": "杨浦区", "data_date": "2026-09-07", "metric": "energy_kwh",
        "intent": "ranking", "group_by": "street", "top_n": 3, "direction": "DESC",
    }
    for message in ("那浦东新区呢", "浦东新区呢？", "换成浦东呢", "那全市呢"):
        resolved = resolve_turn(message, {"active_state": active}, {})
        assert resolved.kind == "scope_patch", message
    for message in ("浦东新区的负载率呢", "杨浦区和浦东新区对比呢", "那浦东新区呢？再查网格"):
        assert resolve_turn(message, {"active_state": active}, {}).kind != "scope_patch", message

    stale_plan = {
        "action": "execute",
        "tasks": [{
            "task_id": "Q1", "role": "query",
            "question": "2026-09-07 浦东新区负载率超过 1% 的网格有几个",
            "query_spec": {
                "district": "浦东新区", "date": "2026-09-07", "metric": "load_ratio",
                "intent": "filter", "threshold": 0.01, "op": ">", "count_of": "grid_id",
            },
        }],
    }
    state = {
        "message": "那浦东新区呢",
        "memory": {"active_state": active, "messages": [], "evidence_index": []},
        "context": {},
    }
    model = LLMClient(enabled=True, api_key="local-test", model="test")
    with patch("app.agents.graph.nodes.understand.generate_json", AsyncMock(return_value=stale_plan)) as llm:
        result = asyncio.run(main_plan_node(state, {"configurable": {"llm_client": model}}))
    llm.assert_not_awaited()
    assert result["action"] == "execute"
    task = result["tasks"][0]
    assert "浦东新区" in task["question"]
    assert "充电量" in task["question"] and "排名前 3 的街道" in task["question"]
    assert "负载率" not in task["question"] and "网格" not in task["question"]
    assert task["extra_params"]["scope"] == {"district": "浦东新区"}
    assert task["extra_params"]["metric"] == "energy_kwh"
    assert result["active_state"]["metric"] == "energy_kwh"
    assert result["active_state"]["intent"] == "ranking"
    assert result["active_state"]["group_by"] == "street"
    assert result["active_state"]["top_n"] == 3
    assert result["active_state"].get("threshold") is None
    assert result["used_fallback_planner"] is True
    assert result["model_error"] == ""


def test_range_compound_slot_extremes_keep_date_and_slot_in_every_answer():
    message = "9月1日到9月7日全市车流量的总量与最高或最低时段"
    data = asyncio.run(_offline_agent().handle_turn(
        ChatTurnRequest(session_id="range-compound-off", message=message)
    )).data.model_dump()
    assert data["status"] == "answered"
    assert [t["status"] for t in data["plan"]] == ["ok", "ok", "ok"]
    assert len(data["outputs"]) == 3
    total, high, low = data["outputs"]
    assert [o["status"] for o in data["outputs"]] == ["ok", "ok", "ok"]
    assert "BETWEEN" in total["sql"] and "date_range" in total["semantic"]["query_spec"]
    for out in (high, low):
        assert "`date`, `slot`" in out["sql"] and "BETWEEN" in out["sql"]
        assert "GROUP BY `date`, `slot`" in out["sql"]
        assert out["semantic"]["query_spec"]["group_by"] == ["date", "slot"]
        assert out["window"]["date_range"] == ["2026-09-01", "2026-09-07"]
        # The single winner must identify both the day and the time slot.
        assert re.search(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}（第 \d+ 段）", out["answer"])
        assert "按每天同一时段汇总" not in out["answer"]
        assert out["table"]["rows"][0]["date"] and "slot" in out["table"]["rows"][0]
        assert out["chart_spec"]["mark"] == "kpi"
        assert out["chart_type"] == "single"
        assert re.search(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", out["chart"]["rows"][0]["label"])
        assert out["link"]["date"] == out["table"]["rows"][0]["date"]
        assert out["link"]["slot"] == out["table"]["rows"][0]["slot"]
    assert "2026-09-01 至 2026-09-07" in data["answer"]
    assert "当前查询不支持该区间" not in data["answer"]
    assert "1,199,520" in total["answer"]


def test_range_load_slot_rankings_are_disambiguated_and_keep_date():
    for message, metric in (
        ("9月1日到9月7日全市充电负荷最低的时段", "charge_load_kw"),
        ("9月1日到9月7日全市充电负荷最高的时段", "charge_load_kw"),
        ("9月1日到9月7日全市充电量最高的时段", "energy_kwh"),
    ):
        data = asyncio.run(_offline_agent().handle_turn(
            ChatTurnRequest(session_id=f"range-load-{metric}", message=message)
        )).data.model_dump()
        assert data["status"] == "answered", (message, data["answer"])
        out = data["outputs"][0]
        assert out["status"] == "ok"
        assert out["semantic"]["query_spec"]["group_by"] == ["date", "slot"]
        assert "GROUP BY `date`, `slot`" in out["sql"] and "BETWEEN" in out["sql"]
        assert metric in out["sql"]
        assert re.search(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}（第 \d+ 段）", out["answer"])
        assert out["table"]["rows"][0].get("date") and out["table"]["rows"][0].get("slot") is not None


def _plan_state(message: str) -> dict:
    return {
        "session_id": "source-followup", "turn_id": "t", "request_id": "r", "mode": "auto",
        "message": message, "memory": {}, "context": {}, "active_state": {}, "tasks": [],
        "decisions": 0, "batch_id": 0, "observations": [], "evidence_records": [],
    }


def _plan_config() -> dict:
    return {"configurable": {
        "settings": AgentSettings(llm_enabled=False, _env_file=None),
        "llm_client": LLMClient(enabled=True, api_key="local-test", model="test"),
        "deadline": time.monotonic() + 30,
    }}


def test_followup_without_source_does_not_inherit_previous_hive_hint():
    # Deterministic fallback must not carry a source restriction from memory.
    plan = fallback_plan(
        "9月1日全市车流量的总量",
        memory={"active_state": {
            "metric": "veh_count", "intent": "aggregate", "group_by": None,
            "source_hint": "hive", "data_date": "2026-09-07",
        }},
        context={},
    )
    assert plan["action"] == "execute" and plan["tasks"]
    assert all(t.get("source_hint") in (None, "auto") for t in plan["tasks"])
    assert "hive" not in json.dumps(plan["tasks"], ensure_ascii=False).lower()

    # Even a model task that copied the old Hive restriction is reset when the current
    # user message does not mention any source.
    polluted = {"action": "execute", "tasks": [{
        "task_id": "Q1", "role": "query",
        "question": "用 hive 查询 2026-09-01 全市车流量总量",
        "source_hint": "hive",
        "query_spec": {"metric": "veh_count", "date": "2026-09-01",
                       "intent": "aggregate", "source": "hive"},
    }]}
    with patch("app.agents.graph.nodes.understand.generate_json", AsyncMock(return_value=polluted)):
        result = asyncio.run(main_plan_node(_plan_state("9月1日全市车流量的总量"), _plan_config()))
    assert result["action"] == "execute" and len(result["tasks"]) == 1
    task = result["tasks"][0]
    assert task.get("source_hint") in (None, "auto")
    assert "source" not in (task.get("query_spec") or {})
    assert "hive" not in str(task.get("question") or "").lower()

    # An explicit source in the current user message is still preserved.
    explicit = {"action": "execute", "tasks": [{
        "task_id": "Q1", "role": "query", "question": "用 hive 查询 2026-09-01 全市车流量总量",
        "source_hint": "hive", "query_spec": {"metric": "veh_count", "date": "2026-09-01", "intent": "aggregate"},
    }]}
    with patch("app.agents.graph.nodes.understand.generate_json", AsyncMock(return_value=explicit)):
        kept = asyncio.run(main_plan_node(_plan_state("用hive查询9月1日全市车流量的总量"), _plan_config()))
    assert kept["tasks"][0].get("source_hint") == "hive"


@pytest.mark.parametrize("stale_reply", [
    "刚才用 Hive 查询 9月1日至9月7日全市车流量总量时超时，没有返回结果，所以这次没有拿到 Hive 的数据。"
    "此前同一口径已从另一数据源查到 139,209,436 辆，可作为参考，但它不是本次 Hive 查询的结果。",
    "2026-09-01 至 2026-09-07 全市的车流量为 139,209,436 辆。",
])
def test_stale_context_direct_reply_is_replaced_with_fresh_query(stale_reply):
    direct = {"action": "direct", "direct_intent": "direct", "direct_reply": stale_reply}
    with patch("app.agents.graph.nodes.understand.generate_json", AsyncMock(return_value=direct)):
        result = asyncio.run(main_plan_node(_plan_state("9月1日全市车流量的总量"), _plan_config()))
    assert result["action"] == "execute" and result["tasks"]
    assert "9月1日" in result["tasks"][0]["question"] or "2026-09-01" in result["tasks"][0]["question"]
    main_step = [s for s in result["steps"] if s.get("stage") == "main_plan"][-1]
    assert "上下文重查" in main_step["tags"] and "规则规划" in main_step["tags"]


def test_stale_context_guard_still_accepts_concept_and_skip_replies():
    concept = {"action": "direct", "direct_intent": "concept",
               "direct_reply": "可以先核对车流量的统计范围。"}
    with patch("app.agents.graph.nodes.understand.generate_json", AsyncMock(return_value=concept)):
        result = asyncio.run(main_plan_node(_plan_state("2026-09-07 全市车流量是多少？"), _plan_config()))
    assert result["action"] == "direct" and not result["tasks"]
    assert "统计范围" in result["direct_reply"]


def test_stale_hive_timeout_reply_end_to_end_runs_mysql_query():
    stale = {"action": "direct", "direct_intent": "direct",
             "direct_reply": "刚才用 Hive 查询超时，没有拿到 Hive 数据，此前另一数据源查到 139,209,436 辆可作为参考。"}
    agent = AgentOrchestrator(
        ports=SamplePorts(),
        llm_client=LLMClient(enabled=True, api_key="local-test", model="test"),
        settings=AgentSettings(llm_enabled=False, _env_file=None),
    )
    with patch("app.agents.graph.nodes.understand.generate_json", AsyncMock(return_value=stale)):
        data = asyncio.run(agent.handle_turn(ChatTurnRequest(
            session_id="stale-hive-followup", message="9月1日全市车流量的总量",
        ))).data.model_dump()
    assert data["status"] == "answered"
    assert "171,360" in data["answer"]
    assert "超时" not in data["answer"] and "Hive" not in data["answer"]
    assert data["trace"] and data["trace"][0]["engine"] == "mysql"
    main_step = [s for s in data["steps"] if s.get("stage") == "main_plan"][-1]
    assert "上下文重查" in main_step["tags"]


def test_range_threshold_grid_count_with_district_works():
    plan = {"action": "execute", "return_direct": True, "tasks": [{
        "task_id": "Q1", "role": "query",
        "question": "2026年9月1日至9月7日杨浦区负载率超过1%的网格有几个",
        "query_spec": {
            "district": "杨浦区", "date_range": ["2026-09-01", "2026-09-07"],
            "metric": "load_ratio", "intent": "filter", "op": "gt", "threshold": 0.01,
        },
    }]}
    agent = AgentOrchestrator(
        ports=SamplePorts(),
        llm_client=LLMClient(enabled=True, api_key="local-test", model="test"),
        settings=AgentSettings(llm_enabled=False, _env_file=None),
    )
    with patch("app.agents.graph.nodes.understand.generate_json", AsyncMock(return_value=plan)):
        data = asyncio.run(agent.handle_turn(ChatTurnRequest(
            session_id="range-op-fix", message="负载率超过 1% 的网格有几个",
        ))).data.model_dump()
    assert data["status"] == "answered"
    out = data["outputs"][0]
    assert out["status"] == "ok"
    assert "BETWEEN" in out["sql"] and "load_ratio` > " in out["sql"] and "杨浦区" in out["sql"]
    assert out["semantic"]["query_spec"]["op"] == ">"
    assert "去重统计网格" in out["answer"] and "杨浦区" in out["answer"]
    assert "不支持该区间" not in data["answer"]


@pytest.mark.parametrize("raw_op,expected", [
    ("gt", ">"), ("gte", ">="), ("GE", ">="), ("le", "<="),
    ("超过", ">"), ("不低于", ">="), ("≥", ">="), ("!=", "!="), ("<>", "!="),
])
def test_threshold_op_aliases_are_normalized(raw_op, expected):
    question = "2026-09-07 全市负载率网格有几个"
    task = {
        "task_id": "Q1", "role": "query", "question": question,
        "query_spec": {"metric": "load_ratio", "date": "2026-09-07", "intent": "filter",
                       "threshold": 0.01, "op": raw_op},
    }
    conditions = reconcile(task, extract_slots(question), normalize_metric_key)
    assert conditions["op"] == expected
    assert conditions["threshold"] == 0.01


def test_llm_gt_op_filter_query_executes_instead_of_invalid_operator_error():
    plan = {"action": "execute", "return_direct": True, "tasks": [{
        "task_id": "Q1", "role": "query", "question": "2026-09-07 全市负载率超过1%的网格有几个",
        "query_spec": {"metric": "load_ratio", "date": "2026-09-07", "intent": "filter",
                       "threshold": 0.01, "op": "gt"},
    }]}
    agent = AgentOrchestrator(
        ports=SamplePorts(),
        llm_client=LLMClient(enabled=True, api_key="local-test", model="test"),
        settings=AgentSettings(llm_enabled=False, _env_file=None),
    )
    with patch("app.agents.graph.nodes.understand.generate_json", AsyncMock(return_value=plan)):
        data = asyncio.run(agent.handle_turn(ChatTurnRequest(
            session_id="op-gt-fix", message="负载率超过 1% 的网格有几个",
        ))).data.model_dump()
    assert data["status"] == "answered"
    out = data["outputs"][0]
    assert out["status"] in ("ok", "empty")
    assert "阈值比较符无效" not in data["answer"] and "阈值比较符无效" not in out["answer"]
    assert out["semantic"]["query_spec"]["op"] == ">"
    assert out["sql"] and "load_ratio" in out["sql"] and ">" in out["sql"]


def test_duplicate_query_task_from_observe_is_skipped_not_retried():
    first = validate_dag([{
        "task_id": "Q1", "role": "query", "question": "用hive查询9月1日到9月7日全市车流量的总量",
        "source_hint": "hive", "query_spec": {
            "metric": "veh_count", "date_range": ["2026-09-01", "2026-09-07"], "intent": "aggregate",
        },
    }])
    first[0]["status"] = "failed"
    state = _plan_state("用hive查询9月1日到9月7日全市车流量的总量")
    state.update(tasks=first, batch_id=1, decisions=1)
    retry = {"action": "execute", "return_direct": True, "tasks": [{
        "task_id": "Q2", "role": "query", "title": "查询2026年9月1日至9月7日全市车流量总量",
        "question": "查询2026年9月1日至9月7日全市车流量总量",
        "source_hint": "hive",
        "query_spec": {"metric": "veh_count", "date_range": ["2026-09-01", "2026-09-07"], "intent": "aggregate"},
    }]}
    with patch("app.agents.graph.nodes.understand.generate_json", AsyncMock(return_value=retry)):
        result = asyncio.run(main_plan_node(state, _plan_config()))
    assert result["action"] == "direct" and result["batch"] == []
    assert [t["task_id"] for t in result["tasks"]] == ["Q1"]
    assert not result["limit_reason"]
    main_step = [s for s in result["steps"] if s.get("stage") == "main_plan"][-1]
    assert "重复查询已跳过" in main_step["tags"]
    assert "Q2" not in json.dumps(result, ensure_ascii=False, default=str)

    # A genuinely new task alongside a duplicate is still executed, not blocked.
    state2 = _plan_state("用hive查询9月1日到9月7日全市车流量的总量")
    state2.update(tasks=first, batch_id=1, decisions=1)
    mixed = {"action": "execute", "tasks": [
        retry["tasks"][0],
        {"task_id": "Q3", "role": "query", "question": "2026-09-02 全市充电量是多少？",
         "source_hint": "mysql", "query_spec": {
             "metric": "energy_kwh", "date": "2026-09-02", "intent": "aggregate",
         }},
    ]}
    with patch("app.agents.graph.nodes.understand.generate_json", AsyncMock(return_value=mixed)):
        result2 = asyncio.run(main_plan_node(state2, _plan_config()))
    assert result2["action"] == "execute"
    assert [t["task_id"] for t in result2["tasks"]] == ["Q1", "Q3"]
    assert [t["task_id"] for t in result2["batch"]] == ["Q3"]
    main_step2 = [s for s in result2["steps"] if s.get("stage") == "main_plan"][-1]
    assert "重复项已跳过" in main_step2["tags"]


def test_hive_timeout_observe_retry_does_not_execute_twice():
    plan1 = {"action": "execute", "return_direct": False, "tasks": [{
        "task_id": "Q1", "role": "query", "title": "查询2026年9月1日至9月7日全市车流量总量",
        "question": "用hive查询9月1日到9月7日全市车流量的总量",
        "source_hint": "hive",
        "query_spec": {"metric": "veh_count", "date_range": ["2026-09-01", "2026-09-07"], "intent": "aggregate"},
    }]}
    plan2 = {"action": "execute", "return_direct": True, "tasks": [{
        "task_id": "Q2", "role": "query", "title": "2026年9月1日至9月7日全市车流量总量",
        "question": "2026年9月1日至9月7日全市车流量总量",
        "source_hint": "hive",
        "query_spec": {"metric": "veh_count", "date_range": ["2026-09-01", "2026-09-07"], "intent": "aggregate"},
    }]}
    agent = AgentOrchestrator(
        ports=SamplePorts(scenario="hive_timeout"),
        llm_client=LLMClient(enabled=True, api_key="local-test", model="test"),
        settings=AgentSettings(llm_enabled=False, _env_file=None),
    )

    async def run():
        with patch("app.agents.graph.nodes.understand.generate_json",
                   AsyncMock(side_effect=[plan1, plan2])) as mocked:
            result = await agent.handle_turn(ChatTurnRequest(
                session_id="hive-timeout-once", message="用hive查询9月1日到9月7日全市车流量的总量",
            ))
            return result.data.model_dump(), mocked.await_count

    data, calls = asyncio.run(run())
    assert calls == 2
    assert [t["task_id"] for t in data["plan"]] == ["Q1"]
    assert len(data["outputs"]) == 1 and len(data["trace"]) == 1
    assert data["trace"][0]["task_id"] == "Q1" and data["trace"][0]["engine"] == "hive"
    assert "Q2" not in json.dumps({"plan": data["plan"], "outputs": data["outputs"], "steps": data["steps"]},
                                   ensure_ascii=False, default=str)
    assert "存在重复的 task_id" not in data["answer"]
    observe_step = [s for s in data["steps"] if s.get("stage") == "main_plan"][-1]
    assert "重复查询已跳过" in observe_step["tags"]


def test_range_slot_ranking_top_n_keeps_date_in_rows_answer_and_chart():
    message = "9月1日到9月7日全市车流量最高的10个时段"
    data = asyncio.run(_offline_agent().handle_turn(
        ChatTurnRequest(session_id="range-slots-top10", message=message)
    )).data.model_dump()
    assert data["status"] == "answered"
    out = data["outputs"][0]
    assert out["status"] == "ok"
    assert "GROUP BY `date`, `slot`" in out["sql"]
    assert len(out["table"]["rows"]) == 10
    assert all(r.get("date") and r.get("slot") for r in out["table"]["rows"])
    assert [c["key"] for c in out["table"]["columns"][:2]] == ["date", "slot"]
    assert re.search(r"2026-09-01 \d{2}:\d{2}（第 \d+ 段）", out["answer"])
    assert out["answer"].startswith("2026-09-01 至 2026-09-07")
    assert out["chart_type"] == "bar_horizontal"
    assert re.search(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", out["chart"]["rows"][0]["label"])


def test_fact_gate_distinguishes_date_and_slot_for_multi_day_ranking():
    out = {
        "output_id": "rank-range",
        "query_spec": {"intent": "ranking", "direction": "DESC"},
        "answer": "2026-09-01 至 2026-09-07 全市车流量最高的时段是 2026-09-01 17:45（第 72 段），为 419,000 辆。",
        "unit": "辆",
        "table": {"rows": [
            {"date": "2026-09-01", "slot": 72, "veh_count": 419000},
            {"date": "2026-09-01", "slot": 73, "veh_count": 300000},
            {"date": "2026-09-02", "slot": 72, "veh_count": 410000},
        ]},
        "facts": {"row_count": 3, "primary_metric": "veh_count", "intent": "ranking", "order_direction": "DESC"},
    }
    good = "2026-09-01 17:45（第 72 段）最高，为 419,000 辆。"
    assert checked_reply(good, [out], ["rank-range"]) == (good, False)
    for bad in (
        "2026-09-02 17:45（第 72 段）最高，为 410,000 辆。",
        "2026-09-01 18:00（第 73 段）最高，为 300,000 辆。",
    ):
        assert checked_reply(bad, [out], ["rank-range"]) == ("", True)


def test_online_range_slot_ranking_plan_no_longer_fails_validation():
    plan = {
        "action": "execute",
        "return_direct": True,
        "tasks": [
            {"task_id": "Q1", "role": "query", "title": "总量", "output_id": "total",
             "question": "2026年9月1日至9月7日全市车流量总量是多少？",
             "query_spec": {"metric": "veh_count", "date_range": ["2026-09-01", "2026-09-07"],
                            "intent": "aggregate"}},
            {"task_id": "Q2", "role": "query", "title": "最高时段", "output_id": "highest",
             "question": "2026年9月1日至9月7日全市车流量最高的时段是哪个？",
             "query_spec": {"metric": "veh_count", "date_range": ["2026-09-01", "2026-09-07"],
                            "intent": "ranking", "group_by": ["slot"], "direction": "DESC", "top_n": 1}},
            {"task_id": "Q3", "role": "query", "title": "最低时段", "output_id": "lowest",
             "question": "2026年9月1日至9月7日全市车流量最低的时段是哪个？",
             "query_spec": {"metric": "veh_count", "date_range": ["2026-09-01", "2026-09-07"],
                            "intent": "ranking", "group_by": ["slot"], "direction": "ASC", "top_n": 1}},
        ],
    }
    agent = AgentOrchestrator(
        ports=SamplePorts(),
        llm_client=LLMClient(enabled=True, api_key="local-test", model="test"),
        settings=AgentSettings(llm_enabled=False, _env_file=None),
    )

    async def run():
        with patch("app.agents.graph.nodes.understand.generate_json", AsyncMock(return_value=plan)):
            return await agent.handle_turn(ChatTurnRequest(
                session_id="range-compound-on",
                message="9月1日到9月7日全市车流量的总量与最高或最低时段",
            ))

    data = asyncio.run(run()).data.model_dump()
    assert data["status"] == "answered"
    assert [o["status"] for o in data["outputs"]] == ["ok", "ok", "ok"]
    for out in data["outputs"][1:]:
        assert "GROUP BY `date`, `slot`" in out["sql"] and "BETWEEN" in out["sql"]
        assert out["semantic"]["query_spec"]["group_by"] == ["date", "slot"]
        assert re.search(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}（第 \d+ 段）", out["answer"])
        assert "按每天同一时段汇总" not in out["answer"]


def test_slot_ranking_is_not_labelled_or_drawn_as_full_day_curve():
    data = asyncio.run(_offline_agent().handle_turn(
        ChatTurnRequest(session_id="rank10", message="2026-09-07 全市充电量最高的10个时段")
    )).data.model_dump()
    out = data["outputs"][0]
    assert out["status"] == "ok" and out["facts"]["complete_day"] is False
    assert out["facts"]["slot_count"] == 10 and out["facts"]["row_count"] == 10
    assert "peak_slot" not in out["facts"] and "avg_value" not in out["facts"]
    assert out["chart_type"] == "bar_horizontal"
    assert data["chart_type"] == "bar_horizontal"
    assert "全天峰值" not in out["answer"] and "全天均值" not in out["answer"]

    curve = asyncio.run(_offline_agent().handle_turn(
        ChatTurnRequest(session_id="curve96", message="2026-09-07 全市充电负荷曲线")
    )).data.model_dump()
    curve_out = curve["outputs"][0]
    assert curve_out["facts"]["complete_day"] is True
    assert curve_out["facts"]["slot_count"] == 96
    assert curve_out["facts"]["peak_slot"] == 79 and curve_out["facts"]["avg_value"] > 0
    assert curve_out["chart_type"] == "line"
    assert "峰值" in curve_out["answer"] and "96 段" in curve_out["answer"]


def _ranking_result(direction: str = "DESC"):
    rows = [
        {"district": "浦东新区", "pile_count": 4939},
        {"district": "徐汇区", "pile_count": 4257},
        {"district": "闵行区", "pile_count": 3000},
    ]
    if direction == "ASC":
        rows = list(reversed(rows))
    return {
        "output_id": "rank",
        "query_spec": {"intent": "ranking", "direction": direction},
        "answer": "依次为浦东新区（4,939 根）、徐汇区（4,257 根）、闵行区（3,000 根）。",
        "table": {"rows": rows},
        "facts": {"row_count": 3},
    }


@pytest.mark.parametrize("bad", [
    "最高的区约有 4,257 根。",
    "最高的区为徐汇区（4,257 根）。",
    "排名第一的区是徐汇区，共 4,257 根。",
    "最多的区有 4,257 根。",
    "最多的区是浦东新区，共 4,257 根。",
    "徐汇区最高，为 4,257 根。",
    "其中浦东新区最低，为 4,939 根。",
    "徐汇区最多。",
])
def test_fact_gate_rejects_wrong_superlative_claims(bad):
    reply, rejected = checked_reply(bad, [_ranking_result()], ["rank"])
    assert rejected is True and reply == ""


@pytest.mark.parametrize("good", [
    "最多的区约有 4,939 根。",
    "最多的区是浦东新区，共 4,939 根。",
    "排名第一的是浦东新区，4939 根。",
    "浦东新区最多，为 4,939 根。",
    "最低的是闵行区，为 3,000 根。",
    "最多的区是浦东新区。",
])
def test_fact_gate_keeps_correct_superlative_claims(good):
    reply, rejected = checked_reply(good, [_ranking_result()], ["rank"])
    assert rejected is False and reply == good


def test_fact_gate_handles_ascending_rankings_and_facts_driven_extremes():
    asc = _ranking_result("ASC")
    reply, rejected = checked_reply("最高的是浦东新区，4,939 根。", [asc], ["rank"])
    assert reply == "最高的是浦东新区，4,939 根。" and rejected is False
    reply, rejected = checked_reply("排名第一的是浦东新区，4,939 根。", [asc], ["rank"])
    assert rejected is True and reply == ""

    compare = {
        "output_id": "cmp",
        "query_spec": {"intent": "compare"},
        "answer": "浦东新区 4,939 根，徐汇区 4,257 根。",
        "table": {"rows": [
            {"district": "浦东新区", "pile_count": 4939},
            {"district": "徐汇区", "pile_count": 4257},
        ]},
        "facts": {"primary_metric": "pile_count"},
    }
    assert checked_reply("最多的区约有 4,939 根。", [compare], ["cmp"]) == ("最多的区约有 4,939 根。", False)
    assert checked_reply("最多的区约有 4,257 根。", [compare], ["cmp"]) == ("", True)
    assert checked_reply("最高的区为徐汇区（4,257 根）。", [compare], ["cmp"]) == ("", True)


def test_verify_presents_rejects_llm_wrong_superlative_and_keeps_verified_card():
    plan = {
        "action": "execute",
        "return_direct": False,
        "tasks": [{
            "task_id": "Q1", "role": "query", "title": "各行政区充电桩数", "output_id": "rank",
            "question": "上海市各行政区充电桩数量最多的是哪个区？",
            "query_spec": {"metric": "pile_count", "date": "2026-09-07", "intent": "ranking",
                           "group_by": ["district"], "direction": "DESC", "top_n": 1},
        }],
    }
    wrong_reply = "最高的区为徐汇区（4,257 根）。徐汇区最高。结论需要结合统计范围解读。"
    agent = AgentOrchestrator(
        ports=SamplePorts(),
        llm_client=LLMClient(enabled=True, api_key="local-test", model="test"),
        settings=AgentSettings(llm_enabled=False, _env_file=None),
    )
    calls = [plan, {"action": "direct", "direct_intent": "discuss", "direct_reply": wrong_reply}]

    async def fake_generate(*_args, **_kwargs):
        return calls.pop(0) if calls else {"action": "direct", "direct_reply": "结论需要结合统计范围解读。"}

    async def run():
        with patch("app.agents.graph.nodes.understand.generate_json", side_effect=fake_generate):
            return await agent.handle_turn(ChatTurnRequest(
                session_id="verify-superlative",
                message="上海市各行政区充电桩数量最多的是哪个区？",
            ))

    data = asyncio.run(run()).data.model_dump()
    assert data["status"] == "answered"
    assert "杨浦区" in data["answer"] and "199" in data["answer"]
    assert "徐汇区" not in data["answer"] and "4,257" not in data["answer"]
    step = next(s for s in data["steps"] if s.get("stage") == "verify_and_present")
    assert "已保留核验结果" in step["tags"]


def test_grounded_answer_blocks_unbacked_max_and_min_vocabulary():
    rows = [{"district": "浦东新区", "pile_count": 4939}]
    assert grounded_answer("最高的区约有 4,939 根。", "浦东新区充电桩数为 4,939 根。", rows,
                           {"single_value": 4939}, {}, "根") is False
    assert grounded_answer("最低的是闵行区。", "浦东新区充电桩数为 4,939 根。", rows,
                           {"single_value": 4939}, {}, "根") is False


def test_parser_conditions_split_and_explicit_aggregate_wins():
    slots = extract_slots(COMPOUND_Q)
    spec, confidence = parse_rule_based(COMPOUND_Q, slots, default_date="2026-09-07")
    assert spec is None and confidence <= 0.5

    hi_q = "2026-09-07 全市车流量最高的时段是什么"
    hi_spec, _ = parse_rule_based(hi_q, extract_slots(hi_q), default_date="2026-09-07")
    assert hi_spec is not None and hi_spec.limit == 1 and hi_spec.order.direction == "DESC"
    lo_q = "2026-09-07 全市车流量最低的时段是什么"
    lo_spec, _ = parse_rule_based(lo_q, extract_slots(lo_q), default_date="2026-09-07")
    assert lo_spec is not None and lo_spec.limit == 1 and lo_spec.order.direction == "ASC"

    rank_q = "2026-09-07 全市车流量最高的10个时段"
    ranked, _ = parse_rule_based(rank_q, extract_slots(rank_q), default_date="2026-09-07")
    assert ranked.intent == "ranking"
    fixed = apply_conditions(
        ranked,
        {"metric": "veh_count", "date": "2026-09-07", "intent": "aggregate", "group_by": []},
        extract_slots(COMPOUND_Q),
        COMPOUND_Q,
    )
    assert fixed.intent == "aggregate" and fixed.group_by == []
    assert fixed.order is None and fixed.limit is None

    with pytest.raises(ValueError) as exc:
        apply_conditions(hi_spec, {}, extract_slots(COMPOUND_Q), COMPOUND_Q)
    assert "拆分" in str(exc.value) and "不一致" not in str(exc.value)


def test_rewrite_fidelity_guard_blocks_added_extremes_but_allows_real_goals():
    assert extra_requirements(
        "长海路街道把刚结束的用电读数单列，跟往常三日相同刻度比一比，再附日内折线",
        "查询长海路街道前 3 天历史同期负荷",
        {"role": "query", "goal": "history"},
    ) == []
    assert extra_requirements(
        "2026-09-07 全市车流量的总量",
        "2026-09-07 全市车流量的总量与最高/最低时段",
        {"role": "query"},
    )
    assert "改写只补全" in MAIN_PLAN_SYSTEM_PROMPT
    assert "必须拆成多个单意图 query 任务" in MAIN_PLAN_SYSTEM_PROMPT
    assert "veh_count" in MAIN_PLAN_SYSTEM_PROMPT and "没有车流量指标" in MAIN_PLAN_SYSTEM_PROMPT

    state = {
        "session_id": "fidelity", "turn_id": "t", "request_id": "r", "mode": "auto",
        "message": "2026-09-07 全市车流量的总量",
        "memory": {}, "context": {}, "active_state": {}, "tasks": [], "decisions": 0,
        "batch_id": 0, "observations": [], "evidence_records": [],
    }
    config = {"configurable": {
        "settings": AgentSettings(llm_enabled=False, _env_file=None),
        "llm_client": LLMClient(enabled=True, api_key="local-test", model="test"),
        "deadline": time.monotonic() + 30,
    }}
    polluted = {"action": "execute", "tasks": [{
        "task_id": "Q1", "role": "query",
        "question": "2026-09-07 全市车流量的总量与最高/最低时段",
        "query_spec": {"metric": "veh_count", "date": "2026-09-07", "intent": "aggregate"},
    }]}
    with patch("app.agents.graph.nodes.understand.generate_json", AsyncMock(return_value=polluted)):
        result = asyncio.run(main_plan_node(state, config))
    assert len(result["tasks"]) == 1
    assert "最高" not in result["tasks"][0]["question"] and "最低" not in result["tasks"][0]["question"]
    main_step = [s for s in result["steps"] if s.get("stage") == "main_plan"][-1]
    assert "规则规划" in main_step["tags"] and "改写保真降级" in main_step["tags"]


def test_false_metric_refusal_direct_reply_falls_back_to_veh_count_query():
    refusal = {
        "action": "direct",
        "direct_reply": (
            "我这边只有充电运行监测数据（充电负荷、电量、桩数等），没有车流量指标，"
            "所以查不到 2026-09-07 的全市车流量。"
        ),
    }
    agent = AgentOrchestrator(
        ports=SamplePorts(),
        llm_client=LLMClient(enabled=True, api_key="local-test", model="test"),
        settings=AgentSettings(llm_enabled=False, _env_file=None),
    )

    async def run():
        with patch("app.agents.graph.nodes.understand.generate_json", AsyncMock(return_value=refusal)):
            return await agent.handle_turn(ChatTurnRequest(
                session_id="vehicle-refusal", message="2026-09-07 全市车流量是多少？",
            ))

    data = asyncio.run(run()).data.model_dump()
    assert data["status"] == "answered"
    assert "171,360" in data["answer"]
    assert "没有车流量指标" not in data["answer"]
    output = data["outputs"][0]
    assert output["status"] == "ok" and output["chart_type"] == "single"
    assert (output.get("chart_spec") or {}).get("mark") == "kpi"
    step = next(s for s in data["steps"] if s.get("stage") == "main_plan")
    assert "指标误拒纠正" in step["tags"]


@pytest.mark.parametrize("kind,tag", [
    ("timeout", "模型超时"),
    ("rate_limit", "模型限流"),
    ("probe_failed", "模型探针失败"),
    ("unavailable", "模型连接失败"),
    ("empty", "模型返回为空"),
    ("invalid_json", "模型解析失败"),
    ("disabled", "未启用模型"),
])
def test_model_failure_reason_is_observable_in_plan_step(kind, tag):
    state = {
        "session_id": "fail", "turn_id": "t", "request_id": "r", "mode": "auto",
        "message": "上海市有多少根充电桩",
        "memory": {}, "context": {}, "active_state": {}, "tasks": [], "decisions": 0,
        "batch_id": 0, "observations": [], "evidence_records": [],
    }
    config = {"configurable": {
        "settings": AgentSettings(llm_enabled=False, _env_file=None),
        "llm_client": LLMClient(enabled=True, api_key="local-test", model="test"),
        "deadline": time.monotonic() + 30,
    }}
    token = turn_usage.set({"failures": [{"stage": "main_plan", "kind": kind}]})
    try:
        with patch("app.agents.graph.nodes.understand.generate_json", AsyncMock(return_value=None)):
            result = asyncio.run(main_plan_node(state, config))
    finally:
        turn_usage.reset(token)
    main_step = [s for s in result["steps"] if s.get("stage") == "main_plan"][-1]
    assert tag in main_step["tags"]
    assert "模型不可用" not in main_step["tags"]
    assert main_step["detail"] == f"模型失败：{kind}"
