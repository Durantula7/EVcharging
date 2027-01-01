"""Same-session fixed-history reuse: multi-output reuse and change invalidation."""

from __future__ import annotations

import pytest

from app.agents.llm import LLMClient
from app.agents.local_ports import SamplePorts
from app.agents.orchestrator import AgentOrchestrator
from app.agents.settings import AgentSettings
from app.schemas.chat import ChatTurnRequest

pytestmark = pytest.mark.anyio

Q1_FULL = "查询统计9月1日到9月7日全市车流量总和、最高与最低时段"
Q1_SUM = "查询统计9月1日到9月7日全市车流量总和"
Q1_SUM_SORT = "查询统计9月1日到9月7日全市车流量总和、最高与最低时段排序"
Q2 = "查询统计9月1日的充电负荷和闵行区每个街道的车流量"
Q2_SORT = "查询统计9月1日的充电负荷和闵行区每个街道的车流量从高到低排序"
OTHER = "9月1日全市充电桩数量是多少？"


def _settings():
    return AgentSettings(_env_file=None, llm_enabled=False)


def _vf_plan(question: str, payload: dict):
    objective = str(payload.get("objective") or "")
    if "充电负荷" in objective or "充电负荷" in question:
        return {"tool": "query_standard_metric", "arguments": {
            "metric": "charge_load_kw", "intent": "aggregate", "date": "2026-09-01"}}
    if "充电桩" in objective or "充电桩" in question:
        return {"tool": "query_standard_metric", "arguments": {"metric": "pile_count"}}
    if "最高" in question or "最低" in question or "排序" in question:
        return {"tool": "query_standard_metric", "arguments": {
            "metric": "veh_count", "stats": ["sum", "argmax", "argmin"],
            "date_range": ["2026-09-01", "2026-09-07"], "group_by": ["date", "slot"]}}
    return {"tool": "query_standard_metric", "arguments": {
        "metric": "veh_count", "intent": "aggregate",
        "date_range": ["2026-09-01", "2026-09-07"]}}


def make_agent(question_calls: list[dict] | None = None):
    ports = SamplePorts()
    counts = {"main": 0, "plan": 0}
    last_question = {"text": ""}

    async def decide(system, payload, purpose):
        if purpose == "main":
            counts["main"] += 1
            last_question["text"] = str(payload.get("question") or "")
            if payload.get("observations"):
                return {"action": "answer", "answer": "ok",
                        "refs": [o["result_id"] for o in payload["observations"] if o.get("status") in ("ok", "partial")]}
            q = last_question["text"]
            if "充电负荷" in q and "闵行区" in q:
                return {"action": "call", "calls": [
                    {"tool": "query_data", "arguments": {
                        "objective": "查询统计9月1日的充电负荷", "scope": {"date": "2026-09-01"}}},
                    {"tool": "query_data", "arguments": {
                        "objective": "闵行区每个街道的车流量",
                        "scope": {"date": "2026-09-01", "district": "闵行区"}}},
                ]}
            scope = {"date_range": ["2026-09-01", "2026-09-07"]} if "9月1日到9月7日" in q else {}
            args = {"objective": q, "scope": scope}
            return {"action": "call", "calls": [{"tool": "query_data", "arguments": args}]}
        if purpose == "data_plan":
            counts["plan"] += 1
            objective = str(payload.get("objective") or "")
            question = str(payload.get("question") or "")
            q = objective or question
            if "充电负荷" in q and "闵行区" not in q:
                return {"tool": "query_standard_metric", "arguments": {
                    "metric": "charge_load_kw", "intent": "aggregate", "date": "2026-09-01"}}
            if "闵行区每个街道" in question or ("车流量" in objective and "闵行区" in objective):
                return {"tool": "query_standard_metric", "arguments": {
                    "metric": "veh_count", "intent": "aggregate", "group_by": ["district", "street"],
                    "district": "闵行区", "date": "2026-09-01"}}
            return _vf_plan(question or objective, payload)
        return None

    agent = AgentOrchestrator(ports=ports, settings=_settings(), decide=decide,
                              llm_client=LLMClient(enabled=False))
    return agent, ports, counts


async def _ask(agent, sid: str, question: str):
    return (await agent.handle_turn(ChatTurnRequest(
        contract_version=2, session_id=sid, message=question))).data


async def test_repeated_multi_output_question_reuses_previous_turn_zero_reads_zero_model_calls():
    agent, ports, counts = make_agent()
    try:
        first = await _ask(agent, "reuse-multi", Q1_FULL)
        assert first.status == "answered" and len(first.outputs) == 3
        assert first.usage.reads == 1
        first_calls = dict(counts)
        first_output_ids = [o.result_id for o in first.outputs]

        counts.update(main=0, plan=0)
        second = await _ask(agent, "reuse-multi", Q1_FULL + "。")  # trailing punctuation only
        assert second.status == "answered" and len(second.outputs) == 3
        assert second.usage.reads == 0 and second.usage.tool_calls == 0
        assert counts == {"main": 0, "plan": 0}
        assert first_calls["main"] > 0 and first_calls["plan"] > 0
        for prior_id, out in zip(first_output_ids, second.outputs):
            assert out.facts["reused_from"] == {"result_id": prior_id, "turn_id": first.turn_id}
            assert out.trace == []
        assert second.primary_result_id == second.outputs[0].result_id
        assert "复用上次核验结果" in second.answer
        assert any(p.title == "复用上次历史结果" and "无需重新读取" in p.detail for p in second.progress)
        assert "mysql" in next(p.detail for p in second.progress if p.title == "复用上次历史结果")

        # A third identical repeat can resolve evidence through the reused turn again.
        counts.update(main=0, plan=0)
        third = await _ask(agent, "reuse-multi", Q1_FULL)
        assert third.usage.reads == 0 and counts == {"main": 0, "plan": 0}
        assert [o.facts["reused_from"]["result_id"] for o in third.outputs] == [
            o.result_id for o in second.outputs
        ]
    finally:
        ports.db.close()


async def test_repeated_two_part_question_reuses_both_outputs():
    agent, ports, counts = make_agent()
    try:
        first = await _ask(agent, "reuse-q2", Q2)
        assert first.status == "answered" and len(first.outputs) == 2, first.answer
        assert first.usage.reads == 2
        first_ids = [o.result_id for o in first.outputs]

        counts.update(main=0, plan=0)
        second = await _ask(agent, "reuse-q2", Q2)
        assert second.status == "answered" and [o.title for o in second.outputs] == ["全市 9/1 充电负荷", "闵行区 9/1 车流量"]
        assert second.usage.reads == 0 and second.usage.tool_calls == 0
        assert counts == {"main": 0, "plan": 0}
        assert [o.facts["reused_from"]["result_id"] for o in second.outputs] == first_ids
        assert all(o.facts["reused_from"]["turn_id"] == first.turn_id for o in second.outputs)
    finally:
        ports.db.close()


async def test_reuse_finds_earlier_matching_turn_after_an_intervening_question():
    agent, ports, counts = make_agent()
    try:
        first = await _ask(agent, "reuse-intervening", Q1_SUM)
        assert first.usage.reads == 1
        mid = await _ask(agent, "reuse-intervening", OTHER)
        assert mid.usage.reads == 1
        counts.update(main=0, plan=0)
        again = await _ask(agent, "reuse-intervening", Q1_SUM)
        assert again.usage.reads == 0
        assert counts == {"main": 0, "plan": 0}
        assert again.outputs[0].facts["reused_from"] == {"result_id": first.outputs[0].result_id, "turn_id": first.turn_id}
    finally:
        ports.db.close()


async def test_adding_extreme_or_sort_terms_invalidates_reuse_and_runs_new_query():
    agent, ports, counts = make_agent()
    try:
        base = await _ask(agent, "no-reuse-extreme", Q1_SUM)
        assert base.status == "answered" and len(base.outputs) == 1 and base.usage.reads == 1

        counts.update(main=0, plan=0)
        extended = await _ask(agent, "no-reuse-extreme", Q1_FULL)
        assert extended.status == "answered", extended.answer
        assert counts["main"] > 0 and counts["plan"] > 0
        assert extended.usage.reads == 1  # fresh read because request semantics changed
        assert len(extended.outputs) == 3
        assert all("reused_from" not in (o.facts or {}) for o in extended.outputs)
        assert {o.facts["intent"] for o in extended.outputs} >= {"aggregate", "ranking"}

        # Reverse direction (fresh session): a cached rich answer must not answer a narrower request.
        counts.update(main=0, plan=0)
        rich_first = await _ask(agent, "no-reuse-narrow", Q1_FULL)
        assert rich_first.status == "answered" and len(rich_first.outputs) == 3
        counts.update(main=0, plan=0)
        narrowed = await _ask(agent, "no-reuse-narrow", Q1_SUM)
        assert narrowed.status == "answered"
        assert counts["main"] > 0 and counts["plan"] > 0
        assert narrowed.usage.reads == 1
        assert len(narrowed.outputs) == 1
        assert all("reused_from" not in (o.facts or {}) for o in narrowed.outputs)

        # Now the fresh narrow answer is itself reusable on repeat.
        counts.update(main=0, plan=0)
        narrowed_again = await _ask(agent, "no-reuse-narrow", Q1_SUM)
        assert narrowed_again.usage.reads == 0 and counts == {"main": 0, "plan": 0}
        assert len(narrowed_again.outputs) == 1
        assert narrowed_again.outputs[0].facts["reused_from"]["result_id"] == narrowed.outputs[0].result_id

        # Adding 排序 to the two-part question must also re-run, never replay old outputs.
        q2_first = await _ask(agent, "no-reuse-sort", Q2)
        assert q2_first.usage.reads == 2
        counts.update(main=0, plan=0)
        q2_sort = await _ask(agent, "no-reuse-sort", Q2_SORT)
        assert q2_sort.status in ("answered", "partial")
        assert counts["main"] > 0 and counts["plan"] > 0
        assert q2_sort.usage.reads > 0
        assert all("reused_from" not in (o.facts or {}) for o in q2_sort.outputs)
        # Exact original remains reusable after the changed variant.
        counts.update(main=0, plan=0)
        q2_repeat = await _ask(agent, "no-reuse-sort", Q2)
        assert q2_repeat.usage.reads == 0 and counts == {"main": 0, "plan": 0}
        assert all(o.facts.get("reused_from") for o in q2_repeat.outputs)
    finally:
        ports.db.close()


async def test_incomplete_previous_turn_is_not_reused():
    ports = SamplePorts()
    plans = iter([
        # First answer omits the requested sum -> incomplete/partial, must not be replayed.
        {"tool": "query_standard_metric", "arguments": {
            "metric": "veh_count", "stats": ["argmax", "argmin"],
            "date_range": ["2026-09-01", "2026-09-07"], "group_by": ["date", "slot"]}},
        {"tool": "query_standard_metric", "arguments": {
            "metric": "veh_count", "stats": ["sum", "argmax", "argmin"],
            "date_range": ["2026-09-01", "2026-09-07"], "group_by": ["date", "slot"]}},
    ])

    async def decide(system, payload, purpose):
        if purpose == "main":
            if payload.get("observations"):
                return {"action": "answer", "answer": "ok",
                        "refs": [o["result_id"] for o in payload["observations"]]}
            return {"action": "call", "calls": [{"tool": "query_data", "arguments": {
                "objective": Q1_FULL, "scope": {"date_range": ["2026-09-01", "2026-09-07"]}}}]}
        if purpose == "data_plan":
            return next(plans)
        return None

    agent = AgentOrchestrator(ports=ports, settings=_settings(), decide=decide, llm_client=LLMClient(enabled=False))
    try:
        first = await _ask(agent, "reuse-incomplete", Q1_FULL)
        assert first.status in ("partial", "answered") and first.unmet, (first.status, first.unmet)
        second = await _ask(agent, "reuse-incomplete", Q1_FULL)
        assert second.usage.reads == 1
        assert second.status == "answered" and not second.unmet
        assert all("reused_from" not in (o.facts or {}) for o in second.outputs)
    finally:
        ports.db.close()
