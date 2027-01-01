"""Exercise real local reads and verify the business answers independently of prompt wording."""
import json

import pytest

from app.agents.data_agent import run_data
from app.agents.evidence.report import _describe_query_output
from app.agents.llm import LLMClient
from app.agents.local_ports import SamplePorts
from app.agents.orchestrator import AgentOrchestrator
from app.schemas.chat import ChatTurnRequest

pytestmark = pytest.mark.anyio


@pytest.fixture
def sample():
    ports = SamplePorts()
    try:
        yield ports
    finally:
        ports.db.close()


@pytest.mark.parametrize("label,key", [
    ("充电桩数", "pile_count"), ("额定容量", "capacity_kw"), ("日均充电负荷", "avg_charge_load_kw"),
])
@pytest.mark.parametrize("breakdown", ["", "每天的", "逐日列出"])
async def test_period_value_and_requested_breakdown(sample, label, key, breakdown):
    async def propose(*args):
        return dict(tool="query_standard_metric", arguments=dict(metric=key, intent="time", group_by=["date"]))

    question = f"9月2日至4日全市{breakdown}{label}是多少？"
    result, = await run_data(dict(objective="查询各日明细", original_question=question,
                                  scope=dict(date_range=["2026-09-02", "2026-09-04"])),
                             dict(ports=sample, decide=propose))
    assert result["status"] == "ok", result["error"]
    assert len(result["rows"]) == (3 if breakdown else 1)
    assert all(key in row and ("date" in row) == bool(breakdown) for row in result["rows"])


async def test_unknown_sql_text_is_discarded_before_retry(sample):
    attempts = []

    async def propose(system, payload, purpose):
        attempts.append(purpose)
        if len(attempts) == 1:
            return dict(tool="submit_read_query", arguments=dict(query="SELECT untrusted FROM unknown_table"))
        assert "untrusted" not in json.dumps(payload)
        assert not sample.calls and payload["correction"]["unknown_fields"] == ["query"]
        return dict(tool="query_standard_metric", arguments=dict(metric="energy_kwh", intent="aggregate"))

    result, = await run_data(dict(objective="查询9月3日全市充电量", scope=dict(date="2026-09-03")),
                             dict(ports=sample, decide=propose))
    assert result["status"] == "ok"
    assert attempts == ["data_plan"] * 2 and len(sample.calls) == 1
    assert "untrusted" not in str(sample.calls)


@pytest.mark.parametrize("verified,expected", [(True, True), (False, False)])
async def test_only_verified_complete_tie_is_described_as_tied(verified, expected):
    rows = [dict(district=label, capacity_kw=12) for label in ("杨浦区", "浦东新区")]
    ev = dict(semantic=dict(include_ties=True, ranked_by=dict(field="capacity_kw", direction="ASC", limit=1)),
              coverage={"tie_count": 2} if verified else {}, unit="kW")
    cols = [dict(key="district", label="区", role="dimension"), dict(key="capacity_kw", label="容量", role="measure")]
    facts = dict(primary_metric="capacity_kw")
    text = _describe_query_output({}, ev, rows, dict(columns=cols), {}, facts)
    assert ("并列最低" in text) == expected and ("tie_count" in facts) == expected
    assert all(row["district"] in text for row in rows)


async def test_repeat_source_applies_without_repeating_a_dropped_measure(sample):
    async def decide(system, payload, purpose):
        followup = "照旧" in payload["question"]
        if purpose == "data_plan":
            assert {"source", "sources"}.isdisjoint(payload)
            return dict(tool="query_standard_metric", arguments=dict(
                metric="charging_veh_count" if followup else "charge_load_kw", intent="aggregate"))
        if not payload["observations"]:
            return dict(action="call", calls=[dict(tool="query_data", arguments=dict(
                scope=dict(district="浦东新区", date="2026-09-06", slot=70),
                objective="查充电车辆数" if followup else "查充电负荷"))])
        obs = payload["observations"][0]
        return dict(action="answer", answer=obs["answer"], refs=[obs["result_id"]])

    agent = AgentOrchestrator(ports=sample, llm_client=LLMClient(enabled=False), decide=decide)
    for text in ["只用 MySQL 查浦东新区9月6日17:15充电负荷", "来源照旧。电量不用了，改看正在充电的车辆数。"]:
        req = ChatTurnRequest(contract_version=2, session_id="reuse-source", message=text)
        data = (await agent.handle_turn(req)).data
        assert data.status == "answered", data.answer
    assert data.outputs[0].facts["primary_metric"] == "charging_veh_count"
    assert data.outputs[0].facts["single_value"] == 0
    assert [e["port"] for e in sample.calls] == ["mysql", "mysql"]


@pytest.mark.parametrize("ids", [["100_122", "134_122"], ["100_122", "138_122"], ["100_122", "100_122"]])
async def test_point_list_cannot_change_the_set(sample, ids):
    async def decide(*args):
        return dict(tool="query_standard_metric", arguments=dict(
            metric="charge_load_kw", grid_id=ids, group_by=["grid_id"], intent="aggregate"))
    values = await run_data(dict(objective="9月2日19:30，网格134_122与网格100_122的充电负荷分别是多少？"),
                            dict(ports=sample, decide=decide))
    if "134_122" in ids:
        assert [v["status"] for v in values] == ["ok", "empty"]
        assert values[0]["rows"][0]["charge_load_kw"] == 0
        assert values[1]["coverage"]["missing_point"]
    else:
        assert not sample.calls


@pytest.mark.parametrize("intent", ["aggregate", "ranking"])
async def test_ordered_list_uses_only_authorized_keys_in_given_order(sample, intent):
    async def propose(system, payload, purpose):
        assert payload["available_tools"] == ["query_standard_metric"] and "candidate_schema" not in payload
        return dict(tool="submit_read_query", arguments=dict(metric="energy_kwh",
                                                             group_by=["district","street"], intent=intent))
    keys = [("黄浦区","外滩街道"), ("闵行区","七宝镇")]
    req = dict(objective="沿用名单查询前一天的充电量", scope=dict(date="2026-09-04"),
               references=[dict(result_id="previous", use="ordered_entities")],
               resolved_refs=[dict(result_id="previous", rows=[dict(district=d,street=s) for d,s in keys])])
    result, = await run_data(req, dict(ports=sample, decide=propose))
    if intent == "ranking":
        assert result["status"] != "ok" and not sample.calls
    else:
        assert [(r["district"], r["street"]) for r in result["rows"]] == keys, result["error"]


async def test_same_point_fallback_only_combines_verified_readings_of_one_scope(sample):
    async def decide(system, payload, purpose):
        if purpose == "data_plan":
            return dict(calls=[dict(tool="query_standard_metric", arguments=dict(metric=m, intent="aggregate"))
                               for m in ("charge_load_kw", "charging_veh_count")])
        if not payload["observations"]:
            return dict(action="call", calls=[dict(tool="query_data", arguments=dict(
                scope=dict(district="浦东新区", date="2026-09-06", slot=70), objective="查询两项指标"))])
        return dict(action="answer", answer="实测充电负荷 99999 kW。",
                    refs=[o["result_id"] for o in payload["observations"]])

    agent = AgentOrchestrator(ports=sample, llm_client=LLMClient(enabled=False), decide=decide)
    data = (await agent.handle_turn(ChatTurnRequest(contract_version=2, session_id="compact",
                                                    message="一句话简报，负荷及充电车辆数。"))).data
    assert data.status == "answered" and "99999" not in data.answer
    # charge_load_kw can be served by the HBase district point projection while
    # charging_veh_count stays on MySQL, so the two verified readings may remain
    # as separate lines instead of one merged sentence.
    assert "110 kW" in data.answer and "0 辆" in data.answer
    assert data.answer.count("。") in (1, 2), data.answer


@pytest.mark.parametrize("mutate", ["none", "order", "subset", "date", "district", "unknown"])
async def test_coalesce_only_the_identical_approved_order_and_read(mutate):
    from app.agents.data_agent.agent import _merge_ordered_calls
    keys = [["黄浦区","外滩街道"], ["闵行区","七宝镇"]]
    fixed = dict(metric="energy_kwh", intent="aggregate", date="2026-09-04")
    calls = [dict(tool="query_standard_metric", arguments=dict(fixed, street=s)) for d,s in keys]
    if mutate == "order":
        calls.reverse()
    elif mutate == "subset":
        calls = calls[:1]
    elif mutate == "date":
        calls[0]["arguments"]["date"] = "2026-09-03"
    elif mutate == "district":
        calls[0]["arguments"]["district"] = "闵行区"
    elif mutate == "unknown":
        calls[0]["unknown"] = True
    combined = _merge_ordered_calls(calls, keys)
    if mutate == "none":
        assert combined == [dict(tool="query_standard_metric", arguments=fixed)]
    else:
        assert combined == calls


async def test_no_local_approximation_after_custom_sql_attempt(sample):
    async def out_of_calls(*args):
        return None

    result, = await run_data(dict(objective="按运营商分组比较装机容量"),
                             dict(ports=sample, decide=out_of_calls, sql_budget={"started":True, "remaining":0}))
    assert result["status"] == "unavailable" and not sample.calls


async def test_null_in_singleton_group_is_not_dropped_or_requeried(sample):
    async def decide(system, payload, purpose):
        if purpose == "data_plan":
            return dict(calls=[dict(tool="query_standard_metric", arguments=dict(
                metric="charge_load_kw", group_by=["grid_id"], grid_id=g, intent="aggregate"))
                               for g in ("100_122", "134_122")])
        assert not payload["observations"]
        return dict(action="call", calls=[dict(tool="query_data", arguments=dict(objective=payload["question"]))])

    agent = AgentOrchestrator(ports=sample, llm_client=LLMClient(enabled=False), decide=decide)
    data = (await agent.handle_turn(ChatTurnRequest(contract_version=2, session_id="null-group",
        message="9月2日19:30，网格134_122与网格100_122的充电负荷分别是多少？"))).data
    assert data.status == "answered" and not data.unmet and len(sample.calls) == 2, data
    assert "134_122" in data.answer and "缺失" in data.answer and "0 kW" in data.answer


@pytest.mark.parametrize("correct_group", [True, False])
async def test_impossible_proposed_date_must_be_replanned_without_masking_a_missing_group(sample, correct_group):
    question = "按建设年份统计全市充电桩额定功率，哪年最大？"
    phases = []

    async def decide(system, payload, purpose):
        phases.append(purpose)
        if purpose == "data_plan":
            if not correct_group:
                return dict(tool="query_standard_metric", arguments=dict(metric="capacity_kw", intent="aggregate"))
            return dict(tool="submit_read_query", arguments=dict(metric="capacity_kw", intent="ranking",
                        group_by=["build_year"], top_n=1, direction="DESC"))
        if purpose == "sql":
            return dict(sql="SELECT build_year, SUM(rated_power_kw) AS capacity_kw FROM dim_pile_info "
                            "WHERE build_year > 0 GROUP BY build_year ORDER BY capacity_kw DESC LIMIT 1")
        obs = payload["observations"]
        if len(obs) < 2:
            assert not sample.calls
            scope = {} if obs else dict(date_range=["2020-01-01","2024-12-31"])
            objective = "按充电桩建成年份汇总全市额定功率" if obs else question
            return dict(action="call", calls=[dict(tool="query_data", arguments=dict(objective=objective, scope=scope))])
        return dict(action="answer", answer=obs[-1]["answer"], refs=[obs[-1]["result_id"]])

    agent = AgentOrchestrator(ports=sample, llm_client=LLMClient(enabled=False), decide=decide)
    data = (await agent.handle_turn(ChatTurnRequest(contract_version=2, session_id="period-repair",
                                                    message=question))).data
    assert phases[:3] == ["main", "main", "data_plan"]
    assert len(sample.calls) == 1, data
    if correct_group:
        assert data.status == "answered" and "并列" in data.answer and not data.unmet, data.answer
    else:
        assert data.status == "partial" and data.unmet


async def test_grouped_sql_result_shorter_than_verified_limit(sample):
    async def decide(system, payload, purpose):
        if purpose == "data_plan":
            return dict(tool="submit_read_query", arguments=dict(metric="energy_kwh", intent="ranking",
                direction="DESC", top_n=4, group_by=["district", "street"]))
        if purpose == "sql":
            return dict(sql="SELECT district, street, SUM(energy_kwh) AS energy_kwh FROM ads_street_daily "
                "WHERE date='2026-09-05' AND district='浦东新区' GROUP BY district, street "
                "ORDER BY energy_kwh DESC LIMIT 4")
        if not payload["observations"]:
            return dict(action="call", calls=[dict(tool="query_data", arguments=dict(
                objective=payload["question"], scope=dict(district="浦东新区",date="2026-09-05")))])
        obs = payload["observations"][0]
        return dict(action="answer", answer="张江镇充电量为 830.25 kWh。", refs=[obs["result_id"]])
    agent = AgentOrchestrator(ports=sample, llm_client=LLMClient(enabled=False), decide=decide)
    data = (await agent.handle_turn(ChatTurnRequest(contract_version=2, session_id="sql-shortfall",
                                        message="9月5日浦东新区充电量前4的街道有哪些？"))).data
    assert data.status == "answered" and "不足 4" in data.answer, data.answer
    assert data.outputs[0].facts["shortfall"] == 3 and len(sample.calls) == 1


@pytest.mark.parametrize("single", [True, False])
async def test_point_group_binding_preserves_the_delegated_subset(sample, single):
    async def decide(*args):
        arguments = dict(metric="charge_load_kw", intent="aggregate", group_by=["grid_id"])
        if single:
            return dict(calls=[dict(tool="submit_read_query", arguments=dict(arguments, grid_id=k))
                               for k in ("134_122","100_122")])
        return dict(tool="query_standard_metric", arguments=arguments)
    req = dict(objective="9月2日19:30，网格134_122与网格100_122的充电负荷分别是多少？",
               scope={"grid_id":"100_122"} if single else {})
    items = await run_data(req, dict(ports=sample, decide=decide))
    expected = ["100_122"] if single else ["134_122","100_122"]
    assert [i["scope"]["grid_id"] for i in items] == expected
    assert len(sample.calls) == len(expected)


async def test_two_corrected_grid_calls_retire_only_their_matched_failures(sample):
    async def decide(system, payload, purpose):
        if purpose == "data_plan":
            return dict(tool="query_standard_metric", arguments=dict(metric="charge_load_kw", intent="aggregate"))
        obs = payload["observations"]
        if any(o["status"] == "ok" for o in obs):
            return dict(action="answer", answer="两格均为零。", refs=[o["result_id"] for o in obs])
        calls = []
        for grid in ["100_122", "134_122"]:
            args = dict(objective=f"查询{grid}的实测充电负荷", scope=dict(date="2026-09-02",slot=79, grid_id=grid))
            if not obs:
                args.update(metric="charge_load_kw", window_mode="fixed", sample_policy="current")
            calls.append(dict(tool="query_data" if obs else "compare_realtime_load", arguments=args))
        return dict(action="call", calls=calls)
    agent = AgentOrchestrator(ports=sample, llm_client=LLMClient(enabled=False), decide=decide)
    data = (await agent.handle_turn(ChatTurnRequest(contract_version=2, session_id="missing-repair",
        message="9月2日19:30，网格134_122与网格100_122的充电负荷分别是多少？"))).data
    assert data.status == "answered" and not data.unmet and "缺失" in data.answer, data.answer
    assert "均为零" not in data.answer and len(sample.calls) == 2


@pytest.mark.parametrize("group", [[], ["grid_id"]])
async def test_filtered_count_uses_result_unit_and_scalar_even_for_custom_request(sample, group):
    async def decide(system, payload, purpose):
        if purpose == "data_plan":
            return dict(tool="submit_read_query", arguments=dict(metric="load_ratio", intent="filter",
                count_of="grid_id", threshold=0.01, op=">", group_by=group))
        assert purpose == "main"
        if not payload["observations"]:
            return dict(action="call", calls=[dict(tool="query_data", arguments=dict(
                objective=payload["question"], scope=dict(district="杨浦区", date_range=["2026-09-02","2026-09-04"])))])
        obs = payload["observations"][0]
        return dict(action="answer", answer=obs["answer"], refs=[obs["result_id"]])

    agent = AgentOrchestrator(ports=sample, llm_client=LLMClient(enabled=False), decide=decide)
    data = (await agent.handle_turn(ChatTurnRequest(contract_version=2,session_id="filter-count",
        message="杨浦区9月2日至4日任一天负载率超过1%的网格有几个？"))).data
    count = sample.db.execute("""SELECT COUNT(DISTINCT grid_id) FROM ads_grid_heatmap JOIN dim_grid USING(grid_id)
        WHERE date BETWEEN '2026-09-02' AND '2026-09-04' AND district='杨浦区' AND valid_slots>0
        AND load_ratio>0.01""").fetchone()[0]
    card, = data.outputs
    assert data.status == "answered" and len(sample.calls) == 1
    assert card.facts["single_value"] == count and card.facts["primary_metric"] == "grid_count"
    assert f"{count} 个" in data.answer and "1%" in data.answer and f"{count}00.00%" not in data.answer
    assert card.model_dump()["semantic"]["metrics"][0]["unit"] == "个"


async def test_custom_count_rejects_grouping_by_counted_key():
    from app.agents.query.sql import bind_generated_sql
    params = dict(metric="load_ratio", intent="filter", count_of="grid_id", threshold=0.01, op=">",
                  group_by=["grid_id"], data_date="2026-09-04")
    with pytest.raises(ValueError, match="被计数"):
        bind_generated_sql("SELECT COUNT(DISTINCT grid_id) AS grid_count FROM ads_grid_heatmap "
                           "WHERE date='2026-09-04' AND load_ratio > 0.01 GROUP BY grid_id",
                           params, "负载率超过1%的网格数")


@pytest.mark.parametrize("main_scope,plan_scope", [
    ({"date_range": ["2025-01-01"] * 2}, {"date_range": ["2025-01-01"] * 2}),
    ({}, {"date": "2024-03-15"}),
    ({"date": "2024-12-01"}, {}),
])
async def test_undated_home_curve_uses_one_snapshot_day(sample, main_scope, plan_scope):
    question = "全市全天充电负荷曲线"

    async def decide(system, payload, purpose):
        if purpose == "data_plan":
            return dict(tool="query_standard_metric", arguments=dict(
                metric="charge_load_kw", intent="time", group_by=["slot"], **plan_scope))
        if payload["observations"]:
            card = payload["observations"][-1]
            return dict(action="answer", answer=card["answer"], refs=[card["result_id"]])
        assert payload["history_calendar"]["default_day"] == "2026-09-07"
        return dict(action="call", calls=[dict(tool="query_data", arguments=dict(
            objective=question, scope=main_scope))])

    agent = AgentOrchestrator(ports=sample, llm_client=LLMClient(enabled=False), decide=decide)
    data = (await agent.handle_turn(ChatTurnRequest(
        contract_version=2, session_id="home-curve", message=question,
        context=dict(page="history", district="杨浦区", metric="charge_load_kw")))).data
    assert data.status == "answered" and not data.unmet, data.answer
    card, = data.outputs
    assert data.primary_result_id == card.result_id and card.status == "ok"
    assert card.window["date"] == "2026-09-07" and card.table.row_count == 96
    assert data.usage.reads == 1 and data.usage.tool_calls == 1
    assert "超出" not in data.answer


async def test_home_curve_explicit_outside_date_is_not_replaced(sample):
    async def decide(*args):
        pytest.fail("User-specified unsupported dates must be rejected before any call")

    agent = AgentOrchestrator(ports=sample, llm_client=LLMClient(enabled=False), decide=decide)
    data = (await agent.handle_turn(ChatTurnRequest(
        contract_version=2, session_id="home-outside", message="2025-01-01 全市全天充电负荷曲线",
        context=dict(page="history", date="2026-09-07")))).data
    assert not data.outputs and not sample.calls and not data.usage.calls
    assert "2025-01-01" in data.answer and "超出" in data.answer


async def test_home_curve_followup_keeps_confirmed_day(sample):
    async def decide(system, payload, purpose):
        if purpose == "data_plan":
            return dict(tool="query_standard_metric", arguments=dict(
                metric="charge_load_kw", intent="time", group_by=["slot"]))
        if payload["observations"]:
            card = payload["observations"][-1]
            return dict(action="answer", answer=card["answer"], refs=[card["result_id"]])
        assert payload["history_calendar"]["default_day"] is None
        day = payload["scope_hints"].get("date") or payload["conditions"]["date"]
        return dict(action="call", calls=[dict(tool="query_data", arguments=dict(
            objective=payload["question"], scope=dict(date=day)))])

    agent = AgentOrchestrator(ports=sample, llm_client=LLMClient(enabled=False), decide=decide)
    for question in ("9月3日全市全天充电负荷曲线", "同一天的全市充电负荷再画一次"):
        data = (await agent.handle_turn(ChatTurnRequest(
            contract_version=2, session_id="curve-day", message=question,
            context=dict(page="history", date="2026-09-07")))).data
        assert data.status == "answered" and not data.unmet, data.answer
        card, = data.outputs
        assert card.window["date"] == "2026-09-03" and card.table.row_count == 96
