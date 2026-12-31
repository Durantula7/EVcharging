"""Port-level checks for host-bound actions and host-owned approvals."""

import pytest

from app.agents.local_ports import DAY, SamplePorts
from app.agents.semantic.metrics import ALL_GRID_TRAFFIC_UNAVAILABLE
from app.schemas.chat import ChatResume
from .test_goal_integrity import ask, focus, gap, proposal, scripted, series

pytestmark = pytest.mark.anyio


@pytest.fixture
def ports():
    sample = SamplePorts()
    try:
        yield sample
    finally:
        sample.db.close()


@pytest.mark.parametrize("action,question", [
    (series("杨浦区"), "杨浦区9月7日18点的滚动预测负荷"),
    (proposal("compare_realtime_load", "实时窗口"), "杨浦区最新实时负荷"),
])
async def test_physical_mysql_exclusion_also_covers_service_reads(ports, action, question):
    result = await ask(scripted(ports, action), "不用 MySQL，查" + question)
    assert not ports.calls and not result.usage.reads
    assert result.status != "answered"


async def test_source_on_history_does_not_pin_independent_forecast(ports):
    query = proposal("query_data", "历史充电量", scope=dict(date=DAY, district="杨浦区"))
    plan = dict(tool="query_standard_metric", arguments=dict(metric="energy_kwh", date=DAY))
    agent = scripted(ports, query, series("浦东新区"), plan=plan)
    result = await ask(agent, "杨浦区9月7日历史充电量只用 Hive 查，浦东新区9月7日18点的滚动预测负荷。")
    assert result.status == "answered", result.answer
    assert sorted(c["port"] for c in ports.calls) == ["forecast", "hive"]
    for card in result.outputs:
        evidence, = card.evidence
        district = "浦东新区" if evidence.expected_source == "forecast" else "杨浦区"
        assert evidence.scope["district"] == district


@pytest.mark.parametrize("omit", ["历史", "预测"])
async def test_a_forecast_and_history_need_independent_proofs(ports, omit):
    query = proposal("query_data", "历史充电量", scope=dict(date=DAY, district="杨浦区"))
    plan = dict(tool="query_standard_metric", arguments=dict(metric="energy_kwh", date=DAY))
    agent = scripted(ports, query if omit == "预测" else series("浦东新区"), plan=plan)
    result = await ask(agent, "杨浦区9月7日历史充电量只用 Hive 查，浦东新区9月7日18点的滚动预测负荷。")
    assert len(ports.calls) == 1 and result.status == "partial"
    assert any(omit in msg for msg in result.unmet)


@pytest.mark.parametrize("case,reads,status", [
    ("reversed", 2, "answered"), ("swapped", 0, "boundary"), ("omitted", 1, "partial")
])
async def test_two_forecasts_bind_each_district_to_its_own_point(ports, case, reads, status):
    first, second = series("杨浦区"), series("浦东新区")
    second["arguments"]["scope"]["slot"] = 77
    if case == "swapped":
        first["arguments"]["scope"]["slot"], second["arguments"]["scope"]["slot"] = 77, 73
    calls = [first] if case == "omitted" else [second, first]
    result = await ask(scripted(ports, *calls), "杨浦区9月7日18点滚动预测负荷和浦东新区9月7日19点滚动预测负荷")
    assert result.status == status and len(ports.calls) == reads
    if case == "omitted":
        assert any("浦东新区" in msg for msg in result.unmet)
    for event in ports.calls:
        filters = event["filters"]
        assert filters["slot"] == {"杨浦区": 73, "浦东新区": 77}[filters["district"]]


@pytest.mark.parametrize("direction,expected", [("下降", "partial"), ("上升", "answered")])
async def test_only_an_observed_trigger_requires_common_grid_recalculation(ports, direction, expected):
    comparison = proposal("compare_realtime_load", "比较同期", sample_policy="daily")
    result = await ask(scripted(ports, comparison),
                       f"长海路街道最新完整窗口比前五天同期怎样，如果负荷{direction}，再固定共同网格复算。")
    assert result.outputs[0].facts["change_pct"] < 0
    assert result.status == expected and len(ports.calls) == 2
    assert any("共同" in msg for msg in result.unmet) == (expected == "partial")


async def test_dependent_read_cannot_race_its_precondition(ports):
    comparison = proposal("compare_realtime_load", "查询同期", sample_policy="daily")
    risk = proposal("analyze_forecast_risk", "预测风险")
    result = await ask(scripted(ports, comparison, risk),
                       "长海路街道最新完整窗口比前五天同期怎样，如果负荷下降，再查下一段预测风险。")
    assert [c["port"] for c in ports.calls] == ["realtime", "mysql"]
    assert result.status == "partial" and any("风险" in msg for msg in result.unmet)


async def test_scope_conflict_is_independent_of_action_order_and_punctuation(ports):
    question = "杨浦区9月7日18点的滚动预测负荷和浦东新区9月7日供需缺口前三个网格"
    result = await ask(scripted(ports, gap("浦东新区"), series("浦东新区")), question)
    assert result.status == "partial"
    assert len(ports.calls) == 1 and ports.calls[0]["port"] == "mysql"
    assert "浦东新区" in ports.calls[0]["params"].values()


async def test_denied_goal_does_not_authorize_a_model_proposal_for_it(ports):
    agent = scripted(ports, series("杨浦区"), gap("杨浦区"))
    await ask(agent, "只查杨浦区9月7日供需缺口前三个网格，别查预测。")
    assert len(ports.calls) == 1 and ports.calls[0]["port"] == "mysql"


async def test_city_confirmation_keeps_original_target_window(ports):
    agent = scripted(ports, proposal("diagnose_fault_window", "诊断异常"))
    first = await ask(agent, "9月6日杨浦区第73至76段负荷为什么异常？")
    assert not ports.calls and first.status == "clarify" and first.clarify.slot == "fault_scope"
    result = await ask(agent, "改查全市", resume=ChatResume(turn_id=first.turn_id, choice_id="city"))
    assert result.turn_id == first.turn_id and result.status == "answered", result.answer
    card, = result.outputs
    assert card.facts["date"] == "2026-09-06" and card.facts["fault_window"] == [73, 76]
    assert all(not ev.scope for ev in card.evidence)


async def test_conflicting_model_reference_cannot_replace_a_clicked_card(ports):
    agent = scripted(ports, gap("杨浦区"))
    selected = await ask(agent, "杨浦区9月7日供需缺口前三个网格")
    second = await ask(scripted(ports, series("浦东新区")), "浦东新区9月7日18点滚动预测负荷")
    ports.calls.clear()
    wrong = proposal("compare_realtime_load", "同一窗口复算", sample_policy="common",
                     references=[dict(result_id=second.primary_result_id, use="window")])
    result = await ask(scripted(ports, wrong), "复用我选中的结果", focus_ref=focus(selected))
    assert not ports.calls and result.outputs[0].status == "rejected"


@pytest.mark.parametrize("with_sibling", [False, True])
async def test_unsupported_population_is_final_without_retries(ports, with_sibling):
    question = "请给出包含无桩网格在内的全市全量车流累计值，9月1日至7日"
    read = proposal("query_data", "统计车流累计值", scope=dict(date_range=["2026-09-01", DAY]))
    calls = [read, read]
    if with_sibling:
        question += "，同时查杨浦区9月7日供需缺口前三个网格。"
        calls.append(gap("杨浦区"))
    result = await ask(scripted(ports, *calls), question)
    assert result.usage.stages == ["main"]
    assert result.answer.count(ALL_GRID_TRAFFIC_UNAVAILABLE) == 1
    assert sum(c.status == "unsupported" for c in result.outputs) == 1
    if with_sibling:
        assert result.status == "partial" and len(ports.calls) == 1
        assert any(c.status == "ok" and c.answer in result.answer for c in result.outputs)
    else:
        assert not ports.calls and result.status == "boundary"
        assert result.answer == ALL_GRID_TRAFFIC_UNAVAILABLE
