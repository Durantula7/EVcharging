"""Independent interval and multi-grid counterexamples on isolated sample data."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from app.agents.conversation.delivery import audit, complete_reply, explicit_outputs
from app.agents.data_agent import run_data
from app.agents.lexicon import extract_slots
from app.agents.llm import LLMClient
from app.agents.local_ports import SamplePorts
from app.agents.orchestrator import AgentOrchestrator
from app.agents.semantic.dsl import threshold_scope
from app.schemas.chat import ChatTurnRequest


@pytest.fixture
def ports():
    p = SamplePorts()
    try:
        yield p
    finally:
        p.db.close()


def read(ports, question, **kwargs):
    plan = dict(tool="query_standard_metric", arguments=kwargs)
    return asyncio.run(run_data({"objective": question}, {"ports": ports, "decide": AsyncMock(return_value=plan)}))[0]


@pytest.mark.parametrize("phrase", ["加起来", "求和", "相加", "加在一起", "总和"])
def test_period_cutoff_on_sum_not_individual_days(ports, phrase):
    q = f"9月4日到5日长海路街道车流量{phrase}，门槛设为7680辆次，超过的网格有几个？"
    ev = read(ports, q, metric="veh_count", intent="filter", count_of="grid_id", op=">", threshold=7680)
    # The 40 grids get 10..49 vehicles per slot. Two days at 40 are exactly
    # the cutoff. One day's highest count is below the cutoff.
    assert ev["rows"] == [{"grid_count": 9}], ev
    assert ev["semantic"]["query_spec"]["threshold_scope"] == "cumulative"
    assert extract_slots(q).threshold == 7680


def test_explicit_daily_scope_and_mismatched_threshold(ports):
    assert threshold_scope("任一天的车流量加起来") == "any_day"
    assert threshold_scope("每天的车流量加起来") == "all_days"
    assert threshold_scope("9月4日到5日超过阈值") == "row"
    ev = read(ports, "9月4日到5日车流量之和，阈值为4522，严格大于的网格有几个？",
              metric="veh_count", intent="filter", count_of="grid_id", op=">", threshold=4521)
    assert not ports.calls and ev["status"] != "ok"


GRID_QUESTION = "9月2日19:30，网格134_122与网格100_122的充电负荷分别是多少？"


def test_grid_list_binds_only_requested_grid_and_window(ports):
    assert [dict(g.scope)["grid_id"] for g in explicit_outputs(GRID_QUESTION)] == ["134_122", "100_122"]
    for params in ({}, {"grid_id":"112_122"}, {"grid_id":"100_122","slot":75}):
        ev = read(ports, GRID_QUESTION, metric="charge_load_kw", **params)
        assert ev["status"] != "ok" and not ports.calls


@pytest.mark.anyio
@pytest.mark.parametrize("grids", [("100_122",), ("100_122", "134_122")])
async def test_observed_zero_cannot_discharge_another_grid(ports, grids):
    async def decide(system, payload, purpose):
        if purpose == "data_plan":
            return dict(tool="query_standard_metric", arguments={"metric":"charge_load_kw"})
        if not payload["observations"]:
            return dict(action="call", calls=[
                dict(tool="query_data", arguments={"objective":f"{grid}的充电负荷", "scope":{"grid_id":grid}})
                for grid in grids
            ])
        return dict(action="answer", answer="这两个网格均为零。",
                    refs=[o["result_id"] for o in payload["observations"]])
    agent = AgentOrchestrator(ports=ports, llm_client=LLMClient(enabled=False), decide=decide)
    data = (await agent.handle_turn(ChatTurnRequest(
        contract_version=2, session_id="grid-observations", message=GRID_QUESTION))).data
    assert len(ports.calls) == len(grids), data
    assert "100_122" in data.answer and "0 kW" in data.answer
    assert "均为零" not in data.answer
    if len(grids) == 1:
        assert data.status == "partial" and any("134_122" in m for m in data.unmet)
    else:
        assert data.status == "answered" and not data.unmet, data
        assert "134_122" in data.answer and "缺失" in data.answer
        empty = next(card.model_dump() for card in data.outputs if card.status == "empty")
        goals = explicit_outputs(GRID_QUESTION)
        assert len(audit(goals, [empty])[0]) == 1
        empty["evidence"][0]["coverage"].clear()
        assert not audit(goals, [empty])[0]


@pytest.mark.parametrize("show_total", [False, True])
def test_tied_extremes_preserve_interpretation_and_fill_total(show_total):
    goals = explicit_outputs("9月4日全市车流量总量、最高与最低时段")
    proofs = [
        "全市 2026-09-04 各时段车流量合计 9,216 辆（未跨时段去重）。",
        "全市 2026-09-04 车流量最高的时段为 01:00（第 5 段）96 辆。共 96 个时段并列，显示其中一个。",
        "全市 2026-09-04 车流量最低的时段为 01:00（第 5 段）96 辆。共 96 个时段并列，显示其中一个。",
    ]
    facts = dict(zip(goals, proofs, strict=True))
    title = "2026年9月4日全市车流量\n总量 9,216 辆。" if show_total else "全市车流量总量（2026-09-04）\n\n\n"
    analysis = "由于各时段读数相同，此处无法区分波峰和波谷。"
    model = title + "\n最高时段 01:00（第5段）96 辆。\n最低时段 01:00（第5段）96 辆。\n" + analysis
    delivered = complete_reply(model, facts)
    assert delivered.count("9,216") == 1 and delivered.index("9,216") < delivered.index("最高")
    assert delivered.count("01:00") == 2 and delivered.count("并列") == 2
    assert analysis in delivered and "\n\n\n" not in delivered
    assert complete_reply(delivered, facts) == delivered
