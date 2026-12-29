"""Unified conversation-frame regression tests (phrase variants, scope patches, pending offers)."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from app.agents.graph.context import (
    ConversationFrame,
    PendingOffer,
    QueryFrame,
    resolve_turn,
)
from app.agents.graph.nodes.understand import main_plan_node
from app.agents.graph.planning import fallback_plan
from app.agents.llm import LLMClient
from app.agents.local_ports import SamplePorts
from app.agents.orchestrator import AgentOrchestrator, ChatTurnRequest
from app.agents.settings import AgentSettings


COMPARE_ACTIVE = {
    "district": "杨浦区", "street": "长海路街道", "data_date": "2026-09-07",
    "slot": 73, "metric": "charge_load_kw", "days": 5, "historical": True,
    "last_kind": "period_compare",
}
RANK_ACTIVE = {
    "district": "杨浦区", "data_date": "2026-09-07", "metric": "energy_kwh",
    "intent": "ranking", "group_by": "street", "top_n": 3, "direction": "DESC",
}


@pytest.mark.parametrize("question", [
    "长海路街道 2026-09-07 18:00 的充电负荷比前 5 天同期偏高还是偏低？",
    "长海路街道2026-09-07 18点负荷较前5天同时段高还是低",
    "长海路街道 2026-09-07 18:00 的负荷和前5天同一时段相比怎样",
])
def test_fixed_history_compare_paraphrases_share_one_frame(question):
    resolved = resolve_turn(question, {}, {})
    assert resolved.kind == "comparison" and resolved.deterministic
    assert resolved.frame.anchor_mode == "fixed" and resolved.frame.historical is True
    assert resolved.frame.data_date == "2026-09-07" and resolved.frame.slot == 73
    assert resolved.frame.days == 5 and resolved.frame.metric == "charge_load_kw"
    tasks = {t["task_id"]: t for t in resolved.plan["tasks"]}
    assert set(tasks) == {"B", "D"}
    assert tasks["B"]["goal"] == "history"
    assert tasks["B"]["window_ref"] == {
        "date": "2026-09-07", "slot": 73, "timezone": "Asia/Shanghai",
    }
    assert tasks["D"]["operator_id"] == "period_compare"
    assert tasks["D"]["depends_on"] == ["B"]


@pytest.mark.parametrize("question", [
    "长海路街道最新负荷比前五天同期怎样？",
    "长海路街道此刻负荷比前五天同期怎样？",
    "长海路街道刚结束窗口的负荷比前五天同期高还是低？",
    "长海路街道当前负荷较过去五天同期如何？",
])
def test_latest_window_compare_paraphrases_share_one_frame(question):
    resolved = resolve_turn(question, {"active_state": COMPARE_ACTIVE}, {})
    assert resolved.kind == "comparison" and resolved.deterministic
    assert resolved.frame.anchor_mode == "latest_window" and resolved.frame.historical is False
    assert resolved.frame.comparison is True and resolved.frame.days == 5
    tasks = {t["task_id"]: t for t in resolved.plan["tasks"]}
    assert set(tasks) == {"A", "B", "D"}
    assert tasks["A"]["goal"] == "latest" and tasks["B"]["depends_on"] == ["A"]
    assert tasks["D"]["params"] == {"common_only": False, "days": 5, "metric": "charge_load_kw"}


@pytest.mark.parametrize("message,scope", [
    ("那浦东新区呢", {"district": "浦东新区"}),
    ("换成浦东", {"district": "浦东新区"}),
    ("换成全市", {}),
])
def test_scope_patch_after_period_compare_preserves_comparison(message, scope):
    resolved = resolve_turn(message, {"active_state": COMPARE_ACTIVE}, {})
    assert resolved.kind == "scope_patch" and resolved.deterministic
    assert resolved.frame.scope == scope
    assert resolved.frame.comparison is True and resolved.frame.historical is True
    assert resolved.frame.days == 5 and resolved.frame.metric == "charge_load_kw"
    tasks = {t["task_id"]: t for t in resolved.plan["tasks"]}
    assert set(tasks) == {"B", "D"}
    assert tasks["B"]["extra_params"]["scope"] == scope
    assert tasks["B"]["window_ref"]["slot"] == 73


@pytest.mark.parametrize("message,scope", [
    ("那浦东新区呢", {"district": "浦东新区"}),
    ("那全市呢", {}),
    ("那长海路街道呢", {"district": "杨浦区", "street": "长海路街道"}),
    ("那125_120网格呢", {"grid_id": "125_120"}),
])
def test_scope_patch_any_level_preserves_ranking_frame(message, scope):
    resolved = resolve_turn(message, {"active_state": RANK_ACTIVE}, {})
    assert resolved.kind == "scope_patch" and resolved.deterministic
    frame = resolved.frame
    assert frame.scope == scope
    assert frame.metric == "energy_kwh" and frame.intent == "ranking"
    assert frame.group_by == ["street"] and frame.top_n == 3
    assert frame.direction == "DESC" and frame.threshold is None
    assert resolved.plan["tasks"][0]["task_id"] == "Q1"
    assert resolved.plan["active_state"]["intent"] == "ranking"


def test_pending_common_grid_offer_confirmed_and_rejected_end_to_end():
    async def run():
        ports = SamplePorts()
        agent = AgentOrchestrator(ports=ports, settings=AgentSettings(llm_enabled=False))
        await agent.handle_turn(ChatTurnRequest(
            session_id="offer-confirm", message="长海路街道最新负荷比前五天同期怎样？",
        ))
        offer = agent.memory_manager.load("offer-confirm")["active_state"].get("pending_offer")
        assert offer and offer["kind"] == "common_grid_recompute"
        assert offer["frame"]["anchor_mode"] == "fixed"
        ports.calls.clear()
        confirmed = await agent.handle_turn(ChatTurnRequest(session_id="offer-confirm", message="需要"))
        data = confirmed.data.model_dump()
        assert data["status"] == "answered"
        task_ids = {t["task_id"] for t in data["plan"]}
        assert {"B", "G", "D"} <= task_ids
        out = data["outputs"][0]
        assert out["title"] == "共同网格对比" and out["facts"]["common_only"] is True
        assert "common_count" in out["facts"]
        assert agent.memory_manager.load("offer-confirm")["active_state"].get("pending_offer") is None

        await agent.handle_turn(ChatTurnRequest(
            session_id="offer-reject", message="长海路街道最新负荷比前五天同期怎样？",
        ))
        ports.calls.clear()
        rejected = await agent.handle_turn(ChatTurnRequest(session_id="offer-reject", message="不用"))
        assert rejected.data.status == "answered" and "已取消" in rejected.data.answer
        assert not ports.calls
        state = agent.memory_manager.load("offer-reject")["active_state"]
        assert state.get("pending_offer") is None and state.get("outputs")

    asyncio.run(run())


def test_pending_query_offer_binds_to_query_frame_and_short_variants():
    query = QueryFrame(
        metric="charge_load_kw", scope={"district": "浦东新区"}, data_date="2026-09-07",
        slot=73, intent="aggregate",
    )
    conv = ConversationFrame(
        query=QueryFrame(metric="charge_load_kw", scope={"district": "浦东新区"}),
        pending_offer=PendingOffer(kind="query", frame=query, turn_id="t1"),
    )
    for reply in ("好呀", "可以啊", "需要"):
        resolved = resolve_turn(reply, {"active_state": conv.to_active_state()}, {})
        assert resolved.deterministic and resolved.kind == "affinity"
        task = resolved.plan["tasks"][0]
        assert task["task_id"] == "Q1"
        assert task["extra_params"]["scope"] == {"district": "浦东新区"}
        assert task["extra_params"]["slot"] == 73
        assert task["extra_params"]["metric"] == "charge_load_kw"
    rejected = resolve_turn("算了", {"active_state": conv.to_active_state()}, {})
    assert rejected.plan["action"] == "direct" and rejected.plan["tasks"] == []
    assert rejected.plan["active_state"].get("pending_offer") is None


def test_affirmation_without_pending_offer_never_generates_sql():
    active = {**RANK_ACTIVE, "pending_offer": None}
    resolved = resolve_turn("需要", {"active_state": active}, {})
    assert resolved.deterministic and resolved.plan["action"] == "direct"
    assert resolved.plan["tasks"] == []


def test_scoped_diagnostic_does_not_silently_broaden_scope():
    plan = fallback_plan("杨浦区 2026-09-07 傍晚负荷为什么偏低？", {}, {})
    assert plan["action"] == "clarify"
    assert plan["clarify"]["reason_key"] == "unsupported_scope"
    assert plan["tasks"] == []


def test_compound_peak_valley_question_splits_into_structured_tasks():
    plan = fallback_plan("9月7日全市充电负荷合计与峰谷时段", {}, {})
    assert plan["action"] == "execute"
    specs = [t.get("query_spec") for t in plan["tasks"]]
    assert [s["intent"] for s in specs] == ["aggregate", "ranking", "ranking"]
    assert specs[0]["metric"] == "charge_load_kw"
    assert specs[1]["direction"] == "DESC" and specs[1]["top_n"] == 1
    assert specs[2]["direction"] == "ASC" and specs[2]["top_n"] == 1


def test_metric_alias_reply_guard_uses_query_frame_not_keyword_whitelist():
    question = "2026-09-07 18:00 长海路街道充电功率是多少？"
    resolved = resolve_turn(question, {}, {})
    assert resolved.requires_query is True and resolved.frame.metric == "charge_load_kw"
    state = {
        "session_id": "power-guard", "turn_id": "t", "request_id": "r", "mode": "auto",
        "message": question, "memory": {}, "context": {}, "active_state": {}, "tasks": [],
        "decisions": 0, "batch_id": 0, "observations": [], "evidence_records": [],
    }
    config = {"configurable": {
        "settings": AgentSettings(llm_enabled=False, _env_file=None),
        "llm_client": LLMClient(enabled=True, api_key="local-test", model="test"),
        "deadline": 10**12,
    }}
    refusal = {"action": "direct", "direct_reply": "没有充电功率这个指标，查不到。"}
    with patch("app.agents.graph.nodes.understand.generate_json", AsyncMock(return_value=refusal)):
        result = asyncio.run(main_plan_node(state, config))
    assert result["action"] == "execute" and result["tasks"]
    assert "指标误拒纠正" in [t for s in result["steps"] if s.get("stage") == "main_plan" for t in s.get("tags") or []]


def test_structural_fidelity_rejects_added_scope_for_citywide_question():
    question = "2026-09-07 全市充电量是多少？"
    polluted = {"action": "execute", "return_direct": True, "tasks": [{
        "task_id": "Q1", "role": "query", "question": "2026-09-07 杨浦区充电量是多少？",
        "query_spec": {"metric": "energy_kwh", "date": "2026-09-07", "district": "杨浦区", "intent": "aggregate"},
    }]}
    state = {
        "session_id": "fidelity-scope", "turn_id": "t", "request_id": "r", "mode": "auto",
        "message": question, "memory": {}, "context": {}, "active_state": {}, "tasks": [],
        "decisions": 0, "batch_id": 0, "observations": [], "evidence_records": [],
    }
    config = {"configurable": {
        "settings": AgentSettings(llm_enabled=False, _env_file=None),
        "llm_client": LLMClient(enabled=True, api_key="local-test", model="test"),
        "deadline": 10**12,
    }}
    with patch("app.agents.graph.nodes.understand.generate_json", AsyncMock(return_value=polluted)):
        result = asyncio.run(main_plan_node(state, config))
    assert result["action"] == "execute"
    task = result["tasks"][0]
    assert "district" not in (task.get("extra_params") or {})
    assert "杨浦区" not in task["question"]
    tags = [t for s in result["steps"] if s.get("stage") == "main_plan" for t in s.get("tags") or []]
    assert "改写保真降级" in tags


def test_reused_evidence_keeps_actual_engine_metadata():
    async def run():
        ports = SamplePorts()
        agent = AgentOrchestrator(ports=ports, settings=AgentSettings(llm_enabled=False))
        question = "长海路街道 2026-09-07 18:00 的充电负荷比前 5 天同期偏高还是偏低？"
        first = (await agent.handle_turn(ChatTurnRequest(session_id="reuse-engine", message=question))).data.model_dump()
        first_step = next(s for s in first["steps"] if s.get("stage") == "query" and s.get("task_id") == "B")
        engine = first_step.get("engine")
        assert engine in ("mysql", "hive")
        assert f"引擎: {engine}" in first_step["tags"]

        second = (await agent.handle_turn(ChatTurnRequest(session_id="reuse-engine", message=question))).data.model_dump()
        second_plan = {t["task_id"]: t for t in second["plan"]}
        assert second_plan["B"]["status"] == "skipped"
        second_step = next(s for s in second["steps"] if s.get("stage") == "query" and s.get("task_id") == "B")
        assert second_step.get("engine") == engine
        assert f"引擎: {engine}" in second_step["tags"]
        second_trace = next(t for t in second["trace"] if t.get("task_id") == "B")
        assert second_trace.get("engine") == engine

    asyncio.run(run())


def test_fault_window_diagnostic_baseline_task_contract_and_execution():
    plan = fallback_plan("9月7日傍晚负荷为何异常？", {}, {})
    q2 = next(t for t in plan["tasks"] if t["task_id"] == "Q2")
    assert q2["goal"] == "fault_baseline"
    assert q2["extra_params"] == {"baseline_start": "2026-09-02", "baseline_end": "2026-09-06"}
    assert "date" not in q2["extra_params"]

    async def run():
        ports = SamplePorts()
        agent = AgentOrchestrator(ports=ports, settings=AgentSettings(llm_enabled=False))
        data = (await agent.handle_turn(ChatTurnRequest(
            session_id="fault-baseline", message="9月7日傍晚负荷为何异常？",
        ))).data.model_dump()
        statuses = {t["task_id"]: t["status"] for t in data["plan"]}
        assert statuses["Q2"] == "ok"
        trace_by_id = {t.get("task_id"): t for t in data["trace"]}
        assert trace_by_id["Q2"]["status"] == "ok" and trace_by_id["Q2"]["engine"] == "mysql"
        out = data["outputs"][0]
        assert out["status"] == "ok" and out["facts"]["fault_window"] == [69, 80]
        assert out["facts"]["baseline_window_avg_kw"] is not None

    asyncio.run(run())
