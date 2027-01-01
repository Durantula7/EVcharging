"""Context isolation across turns and request-bounded data planning."""

from __future__ import annotations

import json

import pytest

from app.agents.conversation.delivery import Output, complete_reply
from app.agents.llm import LLMClient
from app.agents.local_ports import SamplePorts
from app.agents.orchestrator import AgentOrchestrator
from app.agents.settings import AgentSettings
from app.schemas.chat import ChatTurnRequest

pytestmark = pytest.mark.anyio

Q1 = "查询统计9月1日到9月7日全市车流量总和、最高与最低时段"
Q2 = "查询统计9月1日的充电负荷和闵行区每个街道的车流量"

GROUP_STATEMENT = (
    "2026-09-01 车流量依次为闵行区七宝镇（198,810 辆）、闵行区华漕镇（242,369 辆）、"
    "闵行区古美街道（64,649 辆）、闵行区吴泾镇（4,465 辆）、闵行区新虹街道（231,335 辆）、"
    "闵行区梅陇镇（143,368 辆）、闵行区浦江镇（38,565 辆）、闵行区浦锦街道（38,576 辆）、"
    "闵行区莘庄镇（103,664 辆）、闵行区虹桥镇（126,534 辆）、闵行区颛桥镇（6,559 辆）"
    "（按所选范围内的有桩网格统计（全市共 5,000 格），有效格窗 43,454/43,488）。"
)

GROUP_TABLE_ROWS = [
    ("华漕镇", "242,369"), ("新虹街道", "231,335"), ("七宝镇", "198,810"),
    ("梅陇镇", "143,368"), ("虹桥镇", "126,534"), ("莘庄镇", "103,664"),
    ("古美街道", "64,649"), ("浦锦街道", "38,576"), ("浦江镇", "38,565"),
    ("颛桥镇", "6,559"), ("吴泾镇", "4,465"),
]


def _table(rows):
    head = "| 街镇 | 车流量（辆） |\n|---|---|\n"
    return head + "\n".join(f"| {name} | {num} |" for name, num in rows)


def _settings():
    return AgentSettings(_env_file=None, llm_enabled=False)


async def test_self_contained_question_does_not_inherit_previous_conditions_but_followup_does():
    ports = SamplePorts()
    main_payloads: list[dict] = []
    step = {"n": 0}

    async def decide(system, payload, purpose):
        if purpose == "main":
            main_payloads.append(dict(payload))
            if payload.get("observations"):
                return {"action": "answer", "answer": "ok",
                        "refs": [o["result_id"] for o in payload["observations"] if o.get("status") == "ok"]}
            n = step["n"]
            if n == 0:
                return {"action": "call", "calls": [{"tool": "query_data", "arguments": {
                    "objective": "统计9月1日到9月7日全市车流量总和、最高与最低时段",
                    "scope": {"date_range": ["2026-09-01", "2026-09-07"]}}}]}
            return {"action": "call", "calls": [{"tool": "query_data", "arguments": {
                "objective": payload["question"],
                "scope": {"date": "2026-09-01", "district": "闵行区"}}}]}
        if purpose == "data_plan":
            return {"tool": "query_standard_metric", "arguments": payload.get("conditions", {}) and {
                "metric": "veh_count", "intent": "aggregate", "date": "2026-09-01", "district": "闵行区", "group_by": ["district", "street"],
            } or {"metric": "veh_count", "stats": ["sum", "argmax", "argmin"],
                  "date_range": ["2026-09-01", "2026-09-07"], "group_by": ["date", "slot"]}}
        return None

    agent = AgentOrchestrator(ports=ports, settings=_settings(), decide=decide, llm_client=LLMClient(enabled=False))
    try:
        await agent.handle_turn(ChatTurnRequest(contract_version=2, session_id="ctx-iso", message=Q1))
        step["n"] = 1
        await agent.handle_turn(ChatTurnRequest(contract_version=2, session_id="ctx-iso", message=Q2))
        await agent.handle_turn(ChatTurnRequest(contract_version=2, session_id="ctx-iso", message="闵行区呢？"))

        first_main = main_payloads[0]
        # Second turn is a fresh self-contained question: no prior structured context.
        second_main = next(p for p in main_payloads if p.get("question") == Q2)
        assert second_main["new_topic"] is True
        assert second_main["conditions"] == {}
        assert second_main["results"] == {}
        assert second_main["focus"] is None
        assert second_main["recent"] == []

        # A follow-up with anaphora still sees the previous derived context.
        followup = next(p for p in main_payloads if p.get("question") == "闵行区呢？")
        assert "new_topic" not in followup
        assert followup["conditions"].get("district") == "闵行区"
        assert followup["focus"] is not None
        assert first_main["question"] == Q1
    finally:
        ports.db.close()


async def test_compound_question_sections_stay_isolated_and_extra_stats_are_removed():
    ports = SamplePorts()
    state = {"turn": 0, "plan_i": 0}
    data_plan_questions: list[str] = []

    plan_q1 = {"tool": "query_standard_metric", "arguments": {
        "metric": "veh_count", "stats": ["sum", "argmax", "argmin"],
        "date_range": ["2026-09-01", "2026-09-07"], "group_by": ["date", "slot"],
    }}
    plan_first = {"calls": [
        # requested: plain 9/1 charge load total
        {"tool": "query_standard_metric", "arguments": {"metric": "charge_load_kw", "intent": "aggregate", "date": "2026-09-01"}},
        # unrequested peak-slot ranking added by the planner
        {"tool": "query_standard_metric", "arguments": {"metric": "charge_load_kw", "intent": "ranking", "direction": "DESC", "top_n": 1, "group_by": ["slot"], "date": "2026-09-01"}},
        # sibling sub-agent's metric leaking into this delegation
        {"tool": "query_standard_metric", "arguments": {"metric": "veh_count", "intent": "aggregate", "group_by": ["district", "street"], "district": "闵行区", "date": "2026-09-01"}},
    ]}
    plan_second = {"tool": "query_standard_metric", "arguments": {
        # '每个街道' turned into an invented Top20 ranking
        "metric": "veh_count", "intent": "ranking", "direction": "DESC", "top_n": 20,
        "group_by": ["district", "street"], "district": "闵行区", "date": "2026-09-01",
    }}

    async def decide(system, payload, purpose):
        if purpose == "main":
            if payload.get("observations"):
                return {"action": "answer", "answer": "结果见分项。",
                        "refs": [o["result_id"] for o in payload["observations"] if o.get("status") in ("ok", "partial")]}
            if state["turn"] == 0:
                return {"action": "call", "calls": [{"tool": "query_data", "arguments": {
                    "objective": Q1}}]}
            if state["plan_i"] == 0:
                return {"action": "call", "calls": [
                    {"tool": "query_data", "arguments": {
                        "objective": "查询2026-09-01全市充电负荷（charge_load_kw）的统计：合计/日均/峰值及峰值时段，并给出有效格窗覆盖情况",
                        "scope": {"date": "2026-09-01"}}},
                    {"tool": "query_data", "arguments": {
                        "objective": "查询2026-09-01闵行区各街道（street）车流量（veh_count）合计，按街道分组排名",
                        "scope": {"date": "2026-09-01", "district": "闵行区"}}},
                ]}
        if purpose == "data_plan":
            if state["turn"] == 1:
                data_plan_questions.append(payload.get("question") or "")
            if state["turn"] == 0:
                return plan_q1
            i = state["plan_i"]
            state["plan_i"] += 1
            return plan_first if i == 0 else plan_second
        return None

    agent = AgentOrchestrator(ports=ports, settings=_settings(), decide=decide, llm_client=LLMClient(enabled=False))
    try:
        await agent.handle_turn(ChatTurnRequest(contract_version=2, session_id="ctx-split", message=Q1))
        state["turn"] = 1
        data = (await agent.handle_turn(ChatTurnRequest(contract_version=2, session_id="ctx-split", message=Q2))).data

        # Each parallel sub-agent receives only its own clause as question.
        assert sorted(data_plan_questions) == sorted(["查询统计9月1日的充电负荷", "闵行区每个街道的车流量"])

        # Only the two requested outputs exist: no extra peak slot, no Top20, no duplicate streets.
        assert data.status == "answered"
        assert len(data.outputs) == 2
        assert data.usage.reads == 2
        assert [o.title for o in data.outputs] == ["全市 9/1 充电负荷", "闵行区 9/1 车流量"]
        _, streets = data.outputs
        assert streets.semantic is not None
        assert streets.semantic.query_spec["intent"] == "aggregate"
        assert streets.semantic.query_spec["group_by"] == ["district", "street"]
        assert "top_n" not in streets.semantic.query_spec
        assert "不足" not in data.answer and "Top20" not in data.answer
        assert not any("最高" in o.title for o in data.outputs)
    finally:
        ports.db.close()


def test_complete_reply_keeps_group_table_without_appending_duplicate_prose():
    goal = Output("veh_count", "value", (("date", "2026-09-01"), ("district", "闵行区")))
    facts = {goal: GROUP_STATEMENT}
    answer = "一、全市 9 月 1 日充电负荷\n合计 10,267,076.30 kW。\n\n二、闵行区各街道/镇\n" + _table(GROUP_TABLE_ROWS)

    final = complete_reply(answer, facts)
    assert GROUP_STATEMENT not in final
    assert "| 华漕镇 | 242,369 |" in final

    # If the reply omits some rows, the verified grouped statement is still appended.
    partial = answer.replace("| 吴泾镇 | 4,465 |", "").rstrip()
    assert "吴泾镇" not in partial
    assert GROUP_STATEMENT in complete_reply(partial, facts)
