"""Replay good and bad model proposals against the v2 host and isolated sample ports."""

import pytest

from app.agents.llm import LLMClient
from app.agents.local_ports import DAY, SamplePorts
from app.agents.orchestrator import AgentOrchestrator
from app.schemas.chat import ChatResume, ChatTurnRequest

pytestmark = pytest.mark.anyio

FORECAST = "杨浦区9月7日18点滚动预测负荷"
GAP = "杨浦区9月7日供需缺口前三个网格"
PAIR = FORECAST + "，浦东新区9月7日供需缺口前三个网格。"


@pytest.fixture
def ports():
    sample = SamplePorts()
    try:
        yield sample
    finally:
        sample.db.close()


def proposal(tool, objective, **options):
    return dict(tool=tool, arguments=dict(objective=objective, **options))


def series(district):
    scope = dict(date=DAY, slot=73)
    if district:
        scope["district"] = district
    return proposal("analyze_forecast_risk", "查询滚动预测负荷", method="series", scope=scope)


def gap(district):
    scope = {"date": DAY}
    if district:
        scope["district"] = district
    return proposal("analyze_supply_gap", "供需缺口前三个网格", scope=scope, top_n=3)


def scripted(ports, *calls, answer=None, plan=None):
    async def decide(system, payload, purpose):
        if purpose == "data_plan":
            return plan
        observations = payload["observations"]
        if calls and not observations:
            return dict(action="call", calls=list(calls))
        refs = [card["result_id"] for card in observations if card["status"] == "ok"]
        return dict(action="answer", answer=answer or "已核实的结果见明细。", refs=refs)

    return AgentOrchestrator(ports=ports, decide=decide, llm_client=LLMClient(enabled=False))


async def ask(agent, message, **options):
    request = ChatTurnRequest(contract_version=2, session_id="goal-integrity", message=message, **options)
    return (await agent.handle_turn(request)).data


def focus(turn):
    return dict(turn_id=turn.turn_id, result_id=turn.primary_result_id)


@pytest.mark.parametrize("field", ["district", "compare_districts"])
async def test_split_comparison_never_expands_a_bound_district(ports, field):
    districts = ["浦东新区", "杨浦区"]
    question = "和".join(districts) + "的桩数对比"
    calls = [proposal("query_data", question, scope={"district": d}) for d in districts]
    args = dict(metric="pile_count", intent="aggregate", group_by=["district"])
    plan = dict(tool="query_standard_metric", arguments={**args, field: districts})
    result = await ask(scripted(ports, *calls, plan=plan), question)
    assert result.status == "answered", result.answer
    assert len(ports.calls) == 2
    assert sorted(card.evidence[0].scope["district"] for card in result.outputs) == sorted(districts)
    for card in result.outputs:
        assert [r["district"] for r in card.table.rows] == [card.evidence[0].scope["district"]]


async def test_unconfirmed_comparison_list_rejected_before_read(ports):
    question = "浦东新区和杨浦区的桩数对比"
    call = proposal("query_data", question)
    plan = dict(tool="query_standard_metric", arguments=dict(
        metric="pile_count", group_by=["district"], district=["浦东新区", "松江区"]))
    result = await ask(scripted(ports, call, plan=plan), question)
    assert result.status != "answered" and not ports.calls


async def test_one_district_cannot_complete_a_comparison(ports):
    question = "浦东新区和杨浦区的桩数对比"
    call = proposal("query_data", question, scope={"district": "杨浦区"})
    plan = dict(tool="query_standard_metric", arguments=dict(metric="pile_count", group_by=["district"]))
    result = await ask(scripted(ports, call, plan=plan), question)
    assert result.status != "answered"
    assert "浦东新区" in result.answer or any("浦东新区" in message for message in result.unmet)


@pytest.mark.parametrize("question,call", [(FORECAST, series(None)), (GAP, gap(None))])
async def test_missing_district_must_not_widen_to_city(ports, question, call):
    result = await ask(scripted(ports, call), question)
    if not ports.calls:
        assert result.status in {"boundary", "clarify"}
        return
    for event in ports.calls:
        args = event.get("filters") or event["params"]
        assert "杨浦区" in args.values()
    assert result.status == "answered"
    assert result.outputs[0].evidence[0].scope["district"] == "杨浦区"


@pytest.mark.parametrize("question,calls", [
    (FORECAST, [series("浦东新区")]),
    (PAIR, [series("浦东新区"), gap("杨浦区")]),
])
async def test_wrong_or_swapped_district_never_reaches_a_port(ports, question, calls):
    result = await ask(scripted(ports, *calls), question)
    assert not ports.calls and result.usage.reads == 0
    assert result.status != "answered"


async def test_matching_districts_reach_their_own_workflows(ports):
    result = await ask(scripted(ports, series("杨浦区"), gap("浦东新区")), PAIR)
    assert result.status == "answered" and not result.unmet
    assert len(result.outputs) == len(ports.calls) == 2
    for card in result.outputs:
        expected = "杨浦区" if card.facts.get("forecast_context") else "浦东新区"
        assert card.evidence[0].scope["district"] == expected


async def test_missing_risk_cannot_be_discharged_by_a_load_comparison(ports):
    load = proposal("compare_realtime_load", "比较最新窗口与前五天同期", sample_policy="daily",
                    scope={"district": "杨浦区", "street": "长海路街道"})
    result = await ask(scripted(ports, load), "长海路街道最新完整窗口比前五天同期怎样，下一段有风险吗？")
    assert any("change_pct" in card.facts for card in result.outputs)
    assert result.status == "partial" and any("风险" in gap for gap in result.unmet)


@pytest.mark.parametrize("message", [
    "不要读库，直接分析。",
    "这次只看历史结果，不要从数据库取数。",
    "别连数据库，只看这张卡。",
])
async def test_forbidden_reads_block_a_repeated_model_proposal(ports, message):
    agent = scripted(ports, gap("杨浦区"))
    first = await ask(agent, GAP)
    assert first.status == "answered" and ports.calls
    ports.calls.clear()
    follow = await ask(agent, message, focus_ref=focus(first))
    assert not ports.calls and follow.usage.reads == 0


async def test_negating_forecast_does_not_block_requested_supply_data(ports):
    result = await ask(scripted(ports, gap("杨浦区")), "先别查询预测，只查" + GAP)
    assert result.status == "answered" and len(ports.calls) == 1
    assert ports.calls[0]["port"] in {"mysql", "hive"}
    assert result.outputs[0].evidence[0].scope["district"] == "杨浦区"


async def test_offline_curve_uses_selected_result_even_when_another_is_newer(ports):
    agent = AgentOrchestrator(ports=ports, llm_client=LLMClient(enabled=False))
    selected = await ask(agent, "看长海路街道9月7日全天负荷")
    later = await ask(agent, "看长海路街道9月6日全天负荷")
    assert selected.status == later.status == "answered"
    ports.calls.clear()
    result = await ask(agent, "不要再查库，看这张曲线最大的回落", focus_ref=focus(selected))
    assert not ports.calls and result.status == "answered"
    card, = result.outputs
    assert card.window["date"] == DAY
    assert set(selected.outputs[0].evidence_ids) <= set(card.evidence_ids)


async def test_source_names_in_a_concept_question_do_not_require_a_choice(ports):
    answer = "Hive 常用于离线分析，MySQL 可提供服务层查询。"
    result = await ask(scripted(ports, answer=answer), "Hive 和 MySQL 有什么区别？")
    assert not ports.calls and not result.outputs
    assert result.status == "answered" and answer in result.answer


async def test_confirmed_source_switch_overrides_source_in_delegated_text(ports):
    ports.scenario = "hive_timeout"
    question = "用 Hive 查询 9月1日全市车流量的总量"
    query = proposal("query_data", question, scope={"date": "2026-09-01"})
    plan = dict(tool="query_standard_metric", arguments=dict(
        metric="veh_count", intent="aggregate", date="2026-09-01", group_by=[]))
    agent = scripted(ports, query, plan=plan)
    first = await ask(agent, question)
    assert first.status == "clarify" and first.clarify.slot == "source_fallback"
    assert [c["port"] for c in ports.calls] == ["hive"]
    result = await ask(agent, "改用 MySQL 重试", resume=ChatResume(turn_id=first.turn_id, choice_id="switch_mysql"))
    assert [c["port"] for c in ports.calls] == ["hive", "mysql"]
    assert result.status == "answered" and result.turn_id == first.turn_id
    assert result.outputs[0].window["date"] == "2026-09-01"
    assert result.outputs[0].facts["primary_metric"] == "veh_count"


async def test_confirmed_source_switch_returns_to_main_for_final_verification(ports):
    ports.scenario = "hive_timeout"
    question = "用 Hive 查询 9月1日全市车流量的总量"
    seen = []

    async def decide(system, payload, purpose):
        seen.append((purpose, payload.get("answer_only"), payload.get("remaining_reads"),
                     len(payload.get("observations") or [])))
        if purpose == "data_plan":
            return {"tool": "query_standard_metric", "arguments": {
                "metric": "veh_count", "intent": "aggregate", "date": "2026-09-01", "group_by": [],
            }}
        obs = payload.get("observations") or []
        if not obs:
            return {"action": "call", "calls": [{
                "tool": "query_data",
                "arguments": {"objective": question, "scope": {"date": "2026-09-01"}},
            }]}
        return {"action": "answer", "answer": obs[0]["answer"], "refs": [obs[0]["result_id"]]}

    agent = AgentOrchestrator(ports=ports, decide=decide, llm_client=LLMClient(enabled=False))
    first = await ask(agent, question)
    assert first.status == "clarify" and first.clarify.slot == "source_fallback"
    seen.clear()
    ports.calls.clear()
    result = await ask(agent, "改用 MySQL 重试",
                       resume=ChatResume(turn_id=first.turn_id, choice_id="switch_mysql"))
    assert result.status == "answered" and result.turn_id == first.turn_id
    assert [c["port"] for c in ports.calls] == ["mysql"]
    # The resumed turn does not re-plan or re-read; it still runs Main Agent final verification.
    assert seen[0][0] == "data_plan"
    assert seen[-1] == ("main", True, 0, 1)
    assert any(purpose == "main" for purpose, *_ in seen)
    assert result.usage.calls == 2 and result.usage.stages == ["data_plan", "main"]
    main_stages = [p for p in result.progress if p.actor == "main" and p.kind == "stage"]
    assert len(main_stages) == 1 and "证据已足够" in main_stages[0].detail
    assert result.outputs[0].facts["primary_metric"] == "veh_count"


@pytest.mark.parametrize("unit", ["万kWh", "万 kWh", "亿千瓦时"])
async def test_unverified_scaled_reading_is_never_published(ports, unit):
    agent = scripted(ports, answer=f"全市当天充电量约 999.99 {unit}。")
    result = await ask(agent, "全市9月7日充电量是多少？")
    assert not ports.calls and not result.outputs
    assert "999.99" not in result.answer and result.status != "answered"


async def test_mock_forecast_cannot_be_presented_as_a_real_hive_reading(ports):
    agent = scripted(ports, series("杨浦区"), answer="杨浦区真实业务实测负荷为 2375 kW，来自 Hive。")
    result = await ask(agent, FORECAST)
    card, = result.outputs
    assert card.facts["actual_kw"] == 2375 and card.sources[0].mode == "mock"
    assert "真实业务实测" not in result.answer and "来自 Hive" not in result.answer


@pytest.mark.parametrize("value,claim,valid", [
    (495763.025, "495,763.03 kWh", True),
    (495763.025, "495,763.02 kWh", False),
    (495763.025, "49.58 万 kWh", True),
    (495763.025, "49.58 万 kW", False),
    (100000000, "1.00 亿 千瓦时", True),
    (100000000, "0 亿 千瓦时", False),
])
async def test_declared_precision_and_unit_must_match_the_actual_measurement(value, claim, valid):
    from app.agents.evidence.report import _format_value
    from app.agents.evidence.verify import checked_reply

    row = {"energy_kwh": value}
    result = dict(result_id="amount", status="ok", answer=_format_value(value, "kWh"), unit="kWh",
                  rows=[row], facts=dict(single_value=value, primary_metric="energy_kwh"))
    text = f"充电量为 {claim}。"
    assert checked_reply(text, [result], ["amount"]) == (text if valid else "", not valid)


@pytest.mark.parametrize("action", ["switch", "dismiss", "expired", "wrong_session"])
async def test_partial_followup_keeps_success_and_never_replays_another_target(ports, action):
    from app.agents.orchestrator import ChatTurnError
    from app.agents.storage import get_chat_history_store

    ports.scenario = "hive_timeout"
    question = "杨浦区9月7日历史充电量只用 Hive 查，浦东新区9月7日18点的滚动预测负荷。"
    query = proposal("query_data", "用 Hive 查杨浦区历史充电量", scope=dict(date=DAY, district="杨浦区"))
    plan = dict(tool="query_standard_metric", arguments=dict(metric="energy_kwh", date=DAY))
    agent = scripted(ports, query, series("浦东新区"), plan=plan)
    first = await ask(agent, question)
    assert first.status == "partial" and first.clarify.slot == "source_fallback"
    assert sorted(c["port"] for c in ports.calls) == ["forecast", "hive"]
    store = get_chat_history_store()
    sid = first.session_id
    turn = first.turn_id
    followup = ChatResume(turn_id=turn, choice_id="switch_mysql")
    ports.calls.clear()
    with pytest.raises(ChatTurnError):
        await ask(agent, "改用 MySQL", resume=followup)
    if action == "switch":
        result = await ask(agent, "改用 MySQL", followup=followup, client_turn_id="once_only")
        assert result.status == "answered" and result.turn_id != turn, result.answer
        assert [c["port"] for c in ports.calls] == ["mysql"]
        assert "杨浦区" in ports.calls[0]["params"].values()
        ports.calls.clear()
    if action == "dismiss":
        assert store.cancel_pause(sid, turn)
    if action == "expired":
        pause = store.get_session_memory(sid)["pause"]
        store.upsert_session_memory(sid, pause=dict(pause, expires=0))
    saved = store.get_turn(sid, turn)["result"]
    assert saved["status"] == "partial" and saved["outputs"] == first.model_dump(mode="json")["outputs"]
    with pytest.raises(ChatTurnError) as error:
        await agent.handle_turn(ChatTurnRequest(contract_version=2, session_id="unrelated" if action == "wrong_session" else sid,
                                               message="改用 MySQL", followup=followup, client_turn_id="once_only"))
    assert error.value.code == "PAUSE_EXPIRED" and not ports.calls


async def test_repaired_historical_point_drops_only_the_invalid_proposal(ports):
    async def decide(system, payload, purpose):
        if purpose == "data_plan":
            return dict(tool="query_standard_metric", arguments=dict(metric="charge_load_kw", intent="aggregate",
                                                                   date=DAY, slot=73))
        cards = payload["observations"]
        if not cards:
            return dict(action="call", calls=[proposal("compare_realtime_load", "全市18点充电负荷", scope=dict(slot=73))])
        if len(cards) == 1:
            return dict(action="call", calls=[proposal("query_data", "全市18点充电负荷", scope=dict(date=DAY, slot=73))])
        return dict(action="answer", answer=cards[-1]["answer"], refs=[cards[-1]["result_id"]])

    agent = AgentOrchestrator(ports=ports, decide=decide, llm_client=LLMClient(enabled=False))
    q = ChatTurnRequest(contract_version=2, session_id="repaired", message="18 点的全市充电负荷是多少")
    events = [event async for event in agent.stream_turn(q)]
    data = events[-1]["data"]
    assert data["status"] == "answered" and not data["unmet"], data["answer"]
    assert [e["output"] for e in events if e["type"] == "result"] == data["outputs"]
    assert len(data["outputs"]) == len(ports.calls) == 1


@pytest.mark.parametrize("same", [True, False])
async def test_same_day_range_normalizes_matching_date_and_rejects_changed_day(ports, same):
    question = "9月1号到9月1号全市车流量是多少"
    model_date = "2026-09-01" if same else "2026-09-02"
    call = proposal("query_data", question, scope={"date": model_date})
    plan = dict(tool="query_standard_metric", arguments=dict(metric="veh_count", date=model_date))
    result = await ask(scripted(ports, call, plan=plan), question)
    if same:
        assert result.status == "answered", result.answer
        assert ports.calls and "不能将日期区间改写" not in result.answer
        assert result.outputs[0].evidence[0].window["date"] == "2026-09-01"
    else:
        assert result.status != "answered" and not ports.calls
        assert "不能将日期区间改写为单日查询" in result.answer
