"""Reproduce observed tool decisions with isolated data. No external model calls."""
from types import SimpleNamespace

import pytest

from app.agents.conversation.model import functions
from app.agents.llm import LLMClient, _json_options
from app.agents.local_ports import SamplePorts
from app.agents.orchestrator import AgentOrchestrator
from app.schemas.chat import ChatTurnRequest


def test_compact_schema_and_fast_json_options():
    params = {v["function"]["name"]:v["function"]["parameters"]["properties"] for v in functions()}
    for props in params.values():
        assert not props.keys() & {"requirements", "pending_offer", "checks", "return_direct"}
    assert "slot" not in params["diagnose_fault_window"]["scope"]["properties"]
    for name in ("compare_realtime_load","analyze_forecast_risk"):
        assert "slot_window" not in params[name]["scope"]["properties"]
        assert params[name]["references"]["items"]["properties"]["use"]["enum"] == ["window"]
    assert _json_options(SimpleNamespace(model="deepseek-flash")) == {
        "extra_body":{"thinking":{"type":"disabled"}}}
    assert _json_options(SimpleNamespace(model="another-model")) == {}


def req(text, **kwargs):
    return ChatTurnRequest(contract_version=2, session_id="isolated-contract", message=text, **kwargs)


def agent(ports, decide):
    return AgentOrchestrator(ports=ports, decide=decide, llm_client=LLMClient(enabled=False))


def action(name, objective, **args):
    return dict(action="call", calls=[dict(tool=name, arguments=dict(objective=objective, **args))])


def summarize(obs):
    return dict(action="answer", refs=[o["result_id"] for o in obs], answer=obs[0]["answer"])


@pytest.mark.anyio
@pytest.mark.parametrize("text,slot,state", [
    ("9月7日 18:00 的实时车流量是多少？",73,"review"),
    ("长海路街道最新实时充电负荷是多少？",79,"running"),
])
async def test_realtime_overrides_wrong_historical_read_only(text, slot, state):
    ports = SamplePorts()

    async def decide(system, payload, purpose):
        assert purpose == "main"
        if obs := payload["observations"]:
            return summarize(obs)
        return action("query_data","历史数据",scope=dict(date="2026-09-07",slot=73))

    data = (await agent(ports, decide).handle_turn(req(text))).data
    assert [event["port"] for event in ports.calls] == ["realtime"]
    assert data.status == "answered" and data.outputs[0].window["slot"] == slot
    assert data.outputs[0].facts["data_freshness"]["stream_state"] == state
    assert data.outputs[0].facts["data_freshness"]["badge"] in data.answer


@pytest.mark.anyio
async def test_failed_plan_uses_original_not_a_daily_paraphrase():
    async def decide(system, payload, purpose):
        if purpose == "data_plan":
            return None
        if obs := payload["observations"]:
            return summarize(obs)
        return action("query_data", "按天查看负荷", scope=dict(date_range=["2026-09-02","2026-09-06"]))

    data = (await agent(SamplePorts(), decide).handle_turn(req("9月2日至9月6日全市充电负荷最低的时段"))).data
    assert data.status == "answered" and data.usage.reads == 1
    spec = data.outputs[0].semantic.query_spec
    assert (spec["group_by"],spec["direction"],spec["top_n"]) == (["date","slot"],"ASC",1)


@pytest.mark.anyio
async def test_full_day_alias_deduplicates_overlapping_queries():
    async def decide(system, payload, purpose):
        if purpose == "data_plan":
            return dict(tool="query_standard_metric", arguments=dict(metric="veh_count",stats=["sum","argmax","argmin"]))
        if obs := payload["observations"]:
            return summarize(obs)
        dates = dict(date_range=["2026-09-02","2026-09-05"])
        return dict(action="call", calls=[
            dict(tool="query_data", arguments=dict(scope=scope,objective="汇总车流和极值"))
            for scope in (dates, dict(dates,slot_window=[1,96]))])

    data = (await agent(SamplePorts(), decide).handle_turn(req("9月2日至9月5日全市车流量合计、最高和最低时段"))).data
    assert data.status == "answered" and data.usage.reads == 1 and len(data.outputs) == 3


@pytest.mark.anyio
@pytest.mark.parametrize("scope, expected", [({"city":"上海市"},1), ({"district":"全市"},1),
                                           ({"city":"其他城市"},0), ({"city":"上海市","street":"长海路街道"},0)])
async def test_city_alias_cannot_expand_access(scope, expected):
    async def decide(system, payload, purpose):
        if purpose == "data_plan":
            return dict(tool="query_standard_metric",arguments=dict(intent="ranking",metric="pile_count",
                        group_by=["district"],direction="DESC",top_n=8))
        if obs := payload["observations"]:
            return summarize(obs)
        return action("query_data","按行政区排桩数",scope=scope)

    data = (await agent(SamplePorts(), decide).handle_turn(req("上海市充电桩最多的是哪个区？"))).data
    assert data.usage.reads == expected
    if expected:
        assert data.status == "answered" and len(data.outputs[0].table.rows) == 1
    else:
        assert data.status != "answered"


@pytest.mark.anyio
async def test_local_fault_diagnostic_runs_after_a_prior_local_observation():
    async def decide(system, payload, purpose):
        if purpose == "data_plan":
            return dict(tool="query_standard_metric", arguments=dict(metric="charge_load_kw", intent="time",
                                                                       group_by=["slot"]))
        if payload["observations"]:
            return action("diagnose_fault_window", "诊断异常", scope=dict(date="2026-09-07"))
        return action("query_data", "查看本地曲线", scope=dict(date="2026-09-07",district="杨浦区",slot_window=[69,80]))

    ports = SamplePorts()
    runner = agent(ports, decide)
    first = (await runner.handle_turn(req("9月7日杨浦区第69至80段负荷为什么异常？"))).data
    assert first.status == "answered" and first.clarify is None
    fault_cards = [o for o in first.outputs if o.query_method == "analysis"]
    assert fault_cards and fault_cards[0].status == "ok"
    assert all(ev.scope.get("district") == "杨浦区" for ev in fault_cards[0].evidence)
    assert "杨浦区" in fault_cards[0].answer and "全市" not in fault_cards[0].answer
    assert first.usage.reads >= 5  # one local curve read + four local fault reads


@pytest.mark.anyio
@pytest.mark.parametrize("correct", [True, False])
async def test_same_tool_cannot_use_a_prior_fixed_reference_as_latest(correct):
    old = None

    async def decide(system, payload, purpose):
        if obs := payload["observations"]:
            return summarize(obs)
        if not old:
            return action("compare_realtime_load","查看同期", scope=dict(date="2026-09-07",slot=73),
                          window_mode="fixed",sample_policy="daily")
        if correct and payload.get("notes"):
            return action("compare_realtime_load","查最新同期",window_mode="latest",sample_policy="daily")
        return dict(action="answer",refs=[old.primary_result_id],answer=old.answer)

    runner = agent(SamplePorts(), decide)
    old = (await runner.handle_turn(req("9月7日18点全市负荷比前五天同期怎样？"))).data
    assert old.outputs[0].window["slot"] == 73
    data = (await runner.handle_turn(req("全市最新负荷比前五天同期怎样？"))).data
    if correct:
        assert data.status == "answered" and data.usage.reads == 2 and data.outputs[0].window["slot"] == 79
    else:
        assert data.status == "boundary" and data.usage.reads == 0 and "18:00" not in data.answer


def test_canonical_dimension_keys_for_composite_streets():
    from app.agents.query.conditions import _groups

    for dims in (["street"], ["street","district"], ["district","street"]):
        assert _groups(dims) == ["district","street"]
    with pytest.raises(ValueError):
        _groups(["street","street"])


def test_complete_timeline_does_not_prove_grid_coverage():
    from app.agents.evidence.report import _curve_facts
    from app.agents.evidence.verify import checked_reply_detail

    rows = [dict(slot=i,charge_load_kw=i) for i in range(1,97)]
    facts = _curve_facts(rows)
    assert facts["valid_slots"] == 96 and facts["partial_slot_count"] is None
    assert not facts["complete_coverage"]
    text, rejected, _ = checked_reply_detail("全天 96 段数据齐全，无缺测。", [dict(result_id="r",facts=facts)], ["r"])
    assert rejected and "无缺测" not in text
    full = _curve_facts([dict(row, grid_count=7, observed_count=7) for row in rows])
    assert full["partial_slot_count"] == 0 and full["complete_coverage"]


@pytest.mark.anyio
@pytest.mark.parametrize("follow,expected", [
    ("改成整日盲测呢？", 73),
    ("切换到盲测，看19:00。", 77),
    ("切换到整日盲测，给我全天曲线。", 0),
    ("切换到盲测，给我每个时段的预测。", 0),
    ("切换到盲测，给我96个时段的预测。", 0),
])
async def test_forecast_mode_is_independent_of_time_window(follow, expected):
    async def decide(system, payload, purpose):
        if obs := payload["observations"]:
            return summarize(obs)
        initial = "滚动" in payload["question"]
        scope = dict(district="杨浦区",street="长海路街道",date="2026-09-07")
        if initial:
            scope["slot"] = 73
        return action("analyze_forecast_risk", "查询预测", scope=scope,
                      method="series", experiment="rolling" if initial else "blind")
    runner = agent(SamplePorts(),decide)
    first = (await runner.handle_turn(req("按滚动预测查长海路街道9月7日18:00的充电负荷"))).data
    assert first.outputs[0].link.slot == 73
    second = (await runner.handle_turn(req(follow))).data
    assert second.status == "answered" and second.usage.reads == 1
    output, = second.outputs
    assert output.link.experiment == "blind" and output.link.street == "长海路街道"
    assert output.link.slot == expected
    assert output.facts["forecast_context"]["target_slots"] == ([expected] if expected else list(range(1,97)))


@pytest.mark.anyio
@pytest.mark.parametrize("verb,planned", [("分别查", [73, 77]), ("对比", [73, 77]), ("分别查", [73])])
async def test_change_forecast_mode_preserves_each_requested_point(verb, planned):
    async def decide(system, payload, purpose):
        if obs := payload["observations"]:
            if "切换" in payload["question"]:
                assert bool(payload["missing_outputs"]) == (len(planned) == 1)
            return summarize(obs)  # The draft deliberately includes only one of the requested points.
        first = "滚动" in payload["question"]
        return dict(action="call", calls=[dict(tool="analyze_forecast_risk", arguments=dict(
            objective=f"查询第{slot}段预测负荷", method="series", experiment="rolling" if first else "blind",
            scope=dict(district="杨浦区", street="长海路街道", date="2026-09-07", slot=slot)))
            for slot in ([73] if first else planned)])

    runner = agent(SamplePorts(), decide)
    first = (await runner.handle_turn(req("按滚动预测查长海路街道9月7日18:00的充电负荷"))).data
    assert first.outputs[0].link.slot == 73
    data = (await runner.handle_turn(req(f"切换到盲测，{verb}18:00和19:00的预测负荷"))).data
    assert {(o.link.experiment, o.link.slot) for o in data.outputs if o.link} == {("blind", x) for x in planned}
    assert data.usage.reads == len(planned)
    if len(planned) == 1:
        assert data.status == "partial" and "19:00" in " ".join(data.unmet)
    else:
        assert data.status == "answered" and all(data.answer.count(t) == 1 for t in ("18:00", "19:00"))


def test_reworded_forecast_points_do_not_duplicate_paired_values():
    from app.agents.conversation.delivery import Output, complete_reply

    facts = {Output("predicted_kw", "forecast", (("slot", t),)): f"{h}:00 配对小计 {v} kW，全量 {v+1} kW。"
             for t, h, v in [(73, 18, 100), (77, 19, 200)]}
    answer = "盲测结果：\n\n18:00 约 100 kW\n19:00 约 200 kW\n\n配对样本与全量口径不同。"
    result = complete_reply(answer, facts)
    assert all(result.count(v) == 1 for v in ("100 kW", "200 kW", "101 kW", "201 kW"))
    assert "配对样本与全量口径不同" in result
