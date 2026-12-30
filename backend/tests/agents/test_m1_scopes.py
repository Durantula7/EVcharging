"""Independent predicates must survive binding, execution, and final evidence checks."""
import pytest

from app.agents.conversation.delivery import explicit_outputs
from app.agents.llm import LLMClient
from app.agents.local_ports import SamplePorts
from app.agents.orchestrator import AgentOrchestrator
from app.agents.query.conditions import _bind_excerpt, scoped_sections
from app.schemas.chat import ChatTurnRequest

DAY = "2026-09-07"
EARLIER = "2026-09-06"
CITY = "9月7日全市车流量和9月7日杨浦区车流量各是多少？"
TWO_DAYS = "9月7日全市车流量及9月6日全市车流量各是多少？"
THREE = "9月7日全市车流量和充电车辆数；9月6日全市充电负荷"
TWO_SLOTS = "9月7日18:00实时车流量和9月7日19:00实时车流量分别是多少？"
CHANNELS = "9月7日18:00实时车流量和9月7日18:00历史车流量分别是多少？"


def measure(metric="veh_count", date=DAY, **params):
    return dict(tool="query_standard_metric", arguments=dict(metric=metric, date=date, **params))


def realtime(slot):
    return dict(tool="compare_realtime_load", arguments=dict(
        objective="读取指定窗口车流量", scope=dict(date=DAY, slot=slot), window_mode="fixed",
        metric="veh_count", sample_policy="current"))


async def ask(question, plan=(), windows=()):
    async def decide(system, payload, purpose):
        if purpose == "data_plan":
            return {"calls": list(plan)}
        assert purpose == "main"
        if not payload["observations"]:
            calls = [realtime(s) for s in windows]
            if plan:
                calls.append(dict(tool="query_data", arguments=dict(objective=question, scope={})))
            return dict(action="call", calls=calls)
        ok = [c for c in payload["observations"] if c["status"] == "ok"]
        return dict(action="answer", answer=" ".join(c["answer"] for c in ok) or "无结果",
                    refs=[c["result_id"] for c in ok])

    ports = SamplePorts()
    try:
        agent = AgentOrchestrator(ports=ports, llm_client=LLMClient(enabled=False), decide=decide)
        turn = ChatTurnRequest(contract_version=2, session_id="m1-scopes", message=question)
        return (await agent.handle_turn(turn)).data
    finally:
        ports.db.close()


@pytest.mark.anyio
@pytest.mark.parametrize("question,plan", [
    (CITY, [measure(), measure(district="杨浦区")]),
    (TWO_DAYS, [measure(), measure(date=EARLIER)]),
    (THREE, [measure(), measure("charging_veh_count"), measure("charge_load_kw", EARLIER)]),
    (THREE.replace("；", "，另查"), [measure(), measure("charging_veh_count"), measure("charge_load_kw", EARLIER)]),
])
async def test_scoped_metrics_execute_and_each_requires_its_own_proof(question, plan):
    result = await ask(question, plan)
    assert result.status == "answered" and result.usage.reads == len(plan)
    assert not result.unmet and len(result.outputs) == len(plan)
    if question == CITY:
        assert {c.link.scope for c in result.outputs} == {"city", "district"}
    if len(plan) == 3:
        assert next(c for c in result.outputs if c.facts["primary_metric"] == "charging_veh_count").window["date"] == DAY


@pytest.mark.anyio
@pytest.mark.parametrize("question,plan,windows,expected", [
    (TWO_DAYS, [measure()], (), EARLIER),
    (THREE, [measure(), measure("charge_load_kw", EARLIER)], (), "充电车辆数"),
    (TWO_SLOTS, [], [73], "第77段"),
    (CHANNELS, [measure(slot=73)], [], "第73段实时"),
    (CHANNELS, [], [73], "第73段历史"),
])
async def test_missing_item_does_not_pass_on_another_scope(question, plan, windows, expected):
    result = await ask(question, plan, windows)
    assert result.status == "partial" and any(expected in msg for msg in result.unmet)


@pytest.mark.anyio
async def test_two_realtime_slots_survive_the_main_agent_guard():
    result = await ask(TWO_SLOTS, windows=[73, 77])
    assert result.status == "answered" and result.usage.reads == 2
    assert {c.window["slot"] for c in result.outputs} == {73, 77}
    assert all(c.facts["data_freshness"]["channel"] == "realtime" for c in result.outputs)


@pytest.mark.anyio
async def test_history_and_realtime_same_slot_are_two_independent_answers():
    result = await ask(CHANNELS, plan=[measure(slot=73)], windows=[73])
    assert result.status == "answered" and result.usage.reads == 2
    assert {c.facts["data_freshness"]["channel"] for c in result.outputs} == {"history", "realtime"}


def test_unresolved_date_does_not_default_to_first_predicate():
    with pytest.raises(ValueError):
        _bind_excerpt(TWO_DAYS, {"metric": "veh_count"})
    with pytest.raises(ValueError):
        _bind_excerpt(CITY, {"date": DAY, "metric": "veh_count", "district": "浦东新区"})


def test_street_containing_conjunction_is_not_cut_and_district_only_cannot_prove_it():
    question = "9月7日共和新路街道车流量和9月7日静安区车流量"
    first, second = scoped_sections(question)
    assert first[1].street == "共和新路街道" and not second[1].street
    _, bound = _bind_excerpt(question, dict(metric="veh_count", district="静安区", date=DAY))
    assert not bound.street


def test_repetition_is_not_an_extra_requirement_or_different_scope():
    question = "9月7日全市车流量及9月7日全市车流量"
    assert len(explicit_outputs(question)) == 1
    assert _bind_excerpt(question, dict(metric="veh_count", date=DAY))[1].data_date == DAY
    assert [g.op for g in explicit_outputs("9月7日全市车流量总量及最高和最低时段")] == ["sum","argmax","argmin"]


@pytest.mark.parametrize("text", ["9月7日全市车流量，不查9月6日充电车辆数", "若9月7日全市车流量不足才查9月6日充电量",
                                   "9月7日全市车流量或9月6日充电车辆数，任选一项"])
def test_optional_and_negated_clauses_are_not_mandatory(text):
    assert not explicit_outputs(text)
