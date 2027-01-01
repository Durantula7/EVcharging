"""P2 single queries, continuous session memory, SQL binding, grounded wording, and diagnostics."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from app.agents.llm import LLMClient

from app.agents.local_ports import DAY, SamplePorts
from app.agents.orchestrator import AgentOrchestrator, ChatTurnRequest
from app.agents.query.sql import bind_generated_sql
from app.agents.settings import AgentSettings


@pytest.fixture
def ports():
    return SamplePorts()


def build(ports, *, decide=None, **kwargs):
    return AgentOrchestrator(ports=ports, decide=decide, llm_client=LLMClient(enabled=False),
                             settings=AgentSettings(_env_file=None, llm_enabled=False, **kwargs))


def controlled_turns(ports, *turns):
    """Script model choices while exercising the real memory, tools, SQL and result validation."""
    steps = iter(turns)

    async def decide(_system, payload, purpose):
        if purpose == "data_plan":
            return {"tool": "query_standard_metric", "arguments": current["params"]}
        assert purpose == "main"
        if payload.get("observations"):
            seen = payload["observations"]
            return dict(action="answer", answer=seen[0]["answer"], refs=[c["result_id"] for c in seen])
        current.clear()
        current.update(next(steps))
        if "clarify" in current:
            return {"action": "clarify", "clarify": current["clarify"]}
        scope = dict(current.get("scope", {}))
        if current.get("district"):
            scope["district"] = payload["conditions"]["district"]
        args = {"objective": payload["question"], "scope": scope}
        if current.get("use"):
            args["references"] = [{"result_id": payload["focus"]["result_id"], "use": current["use"]}]
        if current.get("tools"):
            calls = [dict(tool=name, arguments={**args, **extra}) for name, extra in current["tools"]]
        else:
            calls = [dict(tool="query_data", arguments=args)]
        return dict(action="call", calls=calls, return_direct=True)

    current = {}
    return build(ports, decide=decide)


async def run_turn(agent, question, sid="branch", **kwargs):
    request = ChatTurnRequest(contract_version=2, session_id=sid, message=question, **kwargs)
    events = [e async for e in agent.stream_turn(request)]
    assert [e["type"] for e in events if e["type"] in {"final", "error"}] == ["final"], events[-1]
    return events[-1]["data"]


def test_course_basics_against_base_tables(ports):
    async def run():
        agent = build(ports)
        from scripts.p2_replay import BASIC, REFERENCE, REWRITES

        cases = list(zip([item[0] for item in BASIC] + REWRITES, REFERENCE * 2, strict=True))
        assert (
            ports.db.execute(
                "SELECT count(*) FROM dim_grid WHERE grid_id NOT IN (SELECT grid_id FROM dim_pile_info)"
            ).fetchone()[0]
            > 0
        )
        for idx, (question, sql) in enumerate(cases):
            data = await run_turn(agent, question, sid=f"basic-{idx}")
            assert data["status"] == "answered", (question, data["answer"])
            out = data["outputs"][0]
            assert out["table"] and out["status"] == "ok"
            port = ports.calls[-1]["port"]
            assert port in ("mysql", "hbase")
            assert out["query_method"] == ("tool_lookup" if port == "hbase" else "semantic")
            assert out["evidence"][0]["mode"] == "mock"
            expected = [tuple(row) for row in ports.db.execute(sql)]
            actual = [tuple(row.values()) for row in out["table"]["rows"]]
            if question == REWRITES[7]:
                # The explicit interval is shown chronologically; verify the peak independently.
                assert out["facts"]["extreme_date"] == expected[0][0]
                assert out["facts"]["extreme_value"] == pytest.approx(expected[0][1])
                expected = [tuple(row) for row in ports.db.execute(
                    "SELECT date, sum(charge_load_kw) * .25 FROM dws_panel GROUP BY date ORDER BY date"
                )]
            elif sql == REFERENCE[8]:
                # GROUP BY does not prescribe a display order. Use the user's requested order.
                expected.sort(key=lambda row: question.index(row[0]))
            assert len(expected) == len(actual)
            for actual_row, reference in zip(actual, expected):
                assert actual_row == pytest.approx(reference), (question, actual, expected)

    asyncio.run(run())


@pytest.mark.parametrize("value", ["百分之一", "百分之1", "百分之一点零", "1％"])
def test_spoken_percentages_equal_numeric_predicate(ports, value):
    result = asyncio.run(run_turn(build(ports), f"负载率大于{value}的网格数量", sid=f"pct-{value}"))
    assert result["outputs"][0]["table"]["rows"] == [{"grid_count": 50}]
    assert 0.01 in ports.calls[-1]["params"].values()


def test_continuous_session_memory_locked_entities_and_topic_switch(ports):
    async def run():
        agent = build(ports)
        first = await run_turn(agent, "日充电量最高的五个街道", sid="mem-ent")
        first_streets = {r["street"] for r in first["outputs"][0]["table"]["rows"]}
        assert len(first_streets) == 5

        # Restart orchestrator -> SQLite SessionMemoryManager preserves active_state + entities!
        agent = controlled_turns(ports, *[
            dict(use="ordered_entities", scope={"date": day}, params={"metric": "energy_kwh"})
            for day in ("2026-09-06", "2026-09-05")
        ], dict(scope={"date": "2026-09-05"}, params=dict(
            metric="energy_kwh", intent="ranking", top_n=5, group_by=["district", "street"])))
        yesterday = await run_turn(agent, "它们昨天呢", sid="mem-ent")
        assert yesterday["outputs"][0]["window"]["date"] == "2026-09-06"
        assert {r["street"] for r in yesterday["outputs"][0]["table"]["rows"]} == first_streets

        two_days = await run_turn(agent, "再看 9 月 5 日呢", sid="mem-ent")
        assert two_days["outputs"][0]["window"]["date"] == "2026-09-05"
        assert {r["street"] for r in two_days["outputs"][0]["table"]["rows"]} == first_streets

        released = await run_turn(agent, "清空范围", sid="mem-ent")
        agent = build(ports)
        all_streets = await run_turn(agent, "9月5日日充电量最高的五个街道", sid="fresh-all")
        assert released["outputs"][0]["table"]["rows"] == all_streets["outputs"][0]["table"]["rows"]

        standalone = await run_turn(agent, "昨日长海路街道全天负荷", sid="stand")
        assert standalone["outputs"][0]["window"]["date"] == "2026-09-06"

        # Threshold follow-ups preserve the comparison and update only the region.
        await run_turn(agent, "杨浦区负载率超过 1% 的网格有几个", sid="thr")
        switch = await run_turn(agent, "换成浦东", sid="thr")
        assert switch["outputs"][0]["table"]["rows"] == [{"grid_count": 1}]
        city = await run_turn(agent, "全市呢", sid="thr")
        assert city["outputs"][0]["table"]["rows"] == [{"grid_count": 50}]
        assert not city["outputs"][0]["evidence"][0]["scope"].get("district")

        # Clean topic switch
        fresh = await run_turn(agent, "新话题，上海市总共有多少根充电桩", sid="thr")
        assert fresh["outputs"][0]["table"]["rows"] == [{"pile_count": 250}]

    asyncio.run(run())


def test_static_assets_and_totals_follow_the_named_level(ports):
    async def run():
        initial = dict(params=dict(metric="charge_load_kw", district="杨浦区", street="长海路街道",
                                   date="2026-09-06", slot=79))
        agent = controlled_turns(
            ports, initial, dict(district=True, params=dict(metric="pile_count", group_by=["district"])),
            dict(params=dict(metric="pile_count")), initial,
            dict(district=True, params=dict(metric="energy_kwh", intent="ranking",
                                            group_by=["district", "street"], top_n=3)), initial,
            dict(district=True, tools=[("compare_realtime_load", {})]),
        )
        await run_turn(agent, "9 月 6 日长海路街道 19:30 充电负荷是多少", sid="lvl")
        assets = await run_turn(agent, "该区的充电桩有多少个", sid="lvl")
        assert assets["outputs"][0]["table"]["rows"] == [{"district": "杨浦区", "pile_count": 199}]
        assert not {"street", "slot"}.intersection(
            {k for k, v in assets["outputs"][0]["evidence"][0]["scope"].items() if v is not None}
        )
        city = await run_turn(agent, "全市呢", sid="lvl")
        assert city["outputs"][0]["table"]["rows"] == [{"pile_count": 250}]

        await run_turn(agent, "9 月 6 日长海路街道 19:30 充电负荷是多少", sid="lvl2")
        ranked = await run_turn(agent, "该区日充电量最高的 3 个街道", sid="lvl2")
        assert {r["street"] for r in ranked["outputs"][0]["table"]["rows"]} == {"长海路街道", "五角场街道"}

        await run_turn(agent, "9 月 6 日长海路街道 19:30 充电负荷是多少", sid="lvl3")
        district = await run_turn(agent, "该区最新完整窗口比前五天同期怎样？", sid="lvl3")
        assert district["outputs"][0]["evidence"][0]["scope"] == {"district": "杨浦区"}
        assert "street" not in ports.calls[-1]["params"]

        agent = build(ports)
        await run_turn(agent, "杨浦区的平均负载率是多少", sid="lvl4")
        whole = await run_turn(agent, "全市呢", sid="lvl4")
        assert whole["outputs"][0]["table"] == (await run_turn(agent, "全市的平均负载率是多少", sid="lvl5"))["outputs"][0]["table"]

    asyncio.run(run())


def test_ambiguous_district_does_not_select_first_map_result(ports):
    async def run():
        agent = controlled_turns(
            ports,
            dict(params=dict(metric="pile_count", group_by=["district"], intent="ranking", top_n=5)),
            dict(clarify=dict(question="请选择行政区", slot="district", reason="上次结果包含多个地区",
                              options=[dict(id="district:浦东新区", label="浦东新区")])),
        )
        await run_turn(agent, "充电桩数量最多的 5 个区", sid="ambig-d")
        ports.calls.clear()
        pause = await run_turn(agent, "该区的充电桩有多少个", sid="ambig-d")
        assert pause["status"] == "clarify" and pause["clarify"]["slot"] == "district"
        assert not ports.calls
        choice = {"turn_id": pause["turn_id"], "choice_id": "district:浦东新区"}
        data = await run_turn(build(ports), "浦东新区", sid="ambig-d", resume=choice)
        assert data["outputs"][0]["table"]["rows"] == [{"district": "浦东新区", "pile_count": 7}]

    asyncio.run(run())


def test_clarification_resume_works_across_restart(ports):
    async def run():
        agent = build(ports)
        data = await run_turn(agent, "杨浦区的负荷是多少", sid="cl-ok")
        assert data["status"] == "clarify"
        resume = {"turn_id": data["turn_id"], "text": "日均负荷"}
        # Restarted orchestrator recovers cleanly from SQLite pause
        restarted = build(ports)
        good = await run_turn(restarted, "日均", sid="cl-ok", resume=resume)
        assert good["status"] == "answered"

    asyncio.run(run())


def test_bound_model_sql_cannot_omit_the_confirmed_scope():
    sql = "SELECT SUM(charge_load_kw) FROM dws_panel p JOIN dim_grid g ON g.grid_id=p.grid_id WHERE g.district='杨浦区' AND p.date='2026-09-07' AND slot=73 LIMIT 10"
    bound, params = bind_generated_sql(sql, {"district": "杨浦区", "data_date": DAY, "slot": 73})
    assert "杨浦区" not in bound and DAY not in bound and set(params.values()) == {"杨浦区", DAY, 73}
    with pytest.raises(ValueError):
        bind_generated_sql(sql, {"district": "浦东新区"})


def test_model_sql_must_keep_group_metric_threshold_and_comparison():
    with pytest.raises(ValueError, match="运营商"):
        bind_generated_sql(
            "SELECT district, COUNT(DISTINCT grid_id) AS grid_count FROM dim_grid GROUP BY district LIMIT 16",
            {},
            "帮我统计各运营商充电站V2G能力占比",
        )
    slots = {
        "metric": "capacity_kw",
        "op": ">",
        "threshold": 0,
        "district": "杨浦区",
        "compare_districts": ["杨浦区", "浦东新区"],
    }
    sql = (
        "SELECT g.district, p.build_year, SUM(p.rated_power_kw) AS total_power_kw "
        "FROM dim_pile_info p JOIN dim_grid g ON g.grid_id=p.grid_id "
        "WHERE g.district IN ('杨浦区','浦东新区') AND p.rated_power_kw > 0 "
        "GROUP BY g.district,p.build_year LIMIT 10"
    )
    question = "按建成年份比较额定功率大于零的桩总功率"
    bound, params = bind_generated_sql(sql, slots, question)
    assert "浦东新区" not in bound and set(params.values()) == {"杨浦区", "浦东新区", 0}
    for invalid in (
        sql.replace("浦东新区", "嘉定区"),
        sql.replace(" > 0", " > 1"),
        sql.replace(" > 0", " >= 0"),
        sql.replace("SUM(p.rated_power_kw)", "COUNT(*)"),
        sql.replace("build_year", "station_id"),
        sql.replace(" AND ", " OR "),
        sql.replace(" AND ", " AND g.street='长海路街道' AND "),
    ):
        with pytest.raises(ValueError):
            bind_generated_sql(invalid, slots, question)


def test_dsl_cannot_replace_explicit_constraints(ports):
    from app.agents.data_agent import run_data

    context = dict(district="杨浦区", metric="load_ratio", threshold=0.01, op=">",
                   count_of="grid_id", date=DAY, intent="filter")
    request = {"objective": "查询指定日期的网格数量", "context": context}
    call = {"tool": "query_standard_metric", "arguments": {}}
    cfg = {"ports": ports, "decide": AsyncMock(return_value=call)}
    receipt = asyncio.run(run_data(request, cfg))[0]
    assert receipt["status"] == "ok"
    assert receipt["semantic"]["query_spec"]["date"] == DAY
    assert receipt["scope"]["district"] == "杨浦区"
    for contrary in (
        dict(slot=79), dict(date="2026-09-02"), dict(district="浦东新区"), dict(threshold=0.02),
        dict(measure_filters=[]), dict(street_keys=[["杨浦区", "长海路街道"]]), dict(order=dict(field="unknown")),
    ):
        call["arguments"] = contrary
        ev = asyncio.run(run_data({**request, "scope": {"slot": 73}}, cfg))[0]
        assert ev["status"] == "insufficient" and not ev["rows"]
    assert len(ports.calls) == 1


def test_model_wording_must_preserve_quantities_and_identifiers():
    from app.agents.evidence.verify import grounded_answer

    draft = "杨浦区 19:30 的充电负荷为 235 kW，负载率为 25%。"
    args = (draft, [{"charge_load_kw": 235, "load_ratio": 0.25}], {}, {"district": "杨浦区"}, "kW")
    assert grounded_answer(draft, *args)
    for unsupported in (
        "杨浦区的充电负荷为 25 kW，负载率为 235%。",
        "浦东新区的负荷为 235 kW。",
        "杨浦区负荷为 -235 kW。",
        "杨浦区负荷为 235 kWh。",
        "杨浦区 19:25 的充电负荷为 235 kW。",
        "杨浦区受政策影响导致负荷上升至 235 kW。",
    ):
        assert not grounded_answer(unsupported, *args)


def test_model_sql_one_call_and_observation_reply_fact_check(ports):
    async def run():
        question = "哪个建成年份的充电桩总额定功率最大"
        valid = (
            "SELECT build_year, SUM(rated_power_kw) AS total_power_kw FROM dim_pile_info "
            "GROUP BY build_year ORDER BY total_power_kw DESC LIMIT 1"
        )
        candidates = iter(["SELECT unknown FROM dim_pile_info", valid])
        purposes = []

        async def decide(_system, payload, purpose):
            purposes.append(purpose)
            if purpose == "data_plan":
                return {"tool": "submit_read_query", "arguments": {}}
            if purpose == "sql":
                return {"sql": next(candidates)}
            assert purpose == "main"
            if payload["observations"]:
                ref = payload["observations"][0]["result_id"]
                return dict(action="answer", answer="杨浦区的负荷是 9234567 kWh。", refs=[ref])
            return dict(action="call", calls=[dict(tool="query_data", arguments=dict(objective=question))])

        agent = build(ports, decide=decide)
        failed = await run_turn(agent, question, sid="invalid")
        assert purposes.count("sql") == 1 and not ports.calls
        assert failed["outputs"][0]["status"] in ("insufficient", "rejected")
        events = [event async for event in agent.stream_turn(
            ChatTurnRequest(contract_version=2, session_id="valid", message=question),
        )]
        assert events[-1]["type"] == "final" and purposes.count("main") == 4
        assert "9234567" not in str(events)
        data = events[-1]["data"]
        assert purposes.count("sql") == 2
        out = data["outputs"][0]
        assert out["query_method"] == "model_sql" and not out["semantic"]["certified"]
        assert len(ports.calls) == 1
        # An unordered tie at LIMIT 1 previously lost one of the two years.
        by_year = dict(ports.db.execute(valid.removesuffix(" ORDER BY total_power_kw DESC LIMIT 1")))
        assert [row["build_year"] for row in out["table"]["rows"]] == sorted(
            year for year, kw in by_year.items() if kw == max(by_year.values())
        )
        assert out["answer"] in data["answer"]

    asyncio.run(run())


def test_business_actions_and_source_on_failure(ports):
    async def run():
        agent = controlled_turns(
            ports, dict(params=dict(metric="missing_rate", date=DAY)),
            dict(tools=[("analyze_supply_gap", {})]),
            dict(tools=[("diagnose_fault_window", {})]),
        )
        for idx, (q, expected_pb) in enumerate(
            (
                ("9月7日的数据缺测情况", "data_quality"),
                ("哪些网格最该扩容？", "supply_gap"),
                ("9 月 7 日傍晚负荷为何异常？", "fault_window"),
            )
        ):
            data = await run_turn(agent, q, sid=f"diag-{idx}")
            output = data["outputs"][0]
            assert output["status"] == "ok", (q, output["answer"])
            if expected_pb == "data_quality":
                assert output["semantic"]["metrics"][0]["key"] == "missing_rate"
            else:
                assert output["query_method"] == "analysis"
                assert ("缺口" if expected_pb == "supply_gap" else "故障") in output["title"]
            assert all(s["mode"] == "mock" for s in output["sources"])
            assert all(t["source"].startswith("mock.") for t in output["trace"])

        ports.scenario = "hbase_timeout"
        failed = await run_turn(build(ports), "用 HBase 查长海路街道 9 月 7 日全天负荷", sid="hb-to")
        out = failed["outputs"][0]
        assert out["status"] == "unavailable" and out["evidence"][0]["mode"] == "mock"
        assert out["evidence"][0]["actual_source"] == "mock.hbase"

    asyncio.run(run())


def test_independent_realtime_and_forecast_keep_the_requested_time(ports):
    async def run():
        agent = controlled_turns(
            ports, dict(scope=dict(district="杨浦区", date=DAY, slot=73),
                        tools=[("compare_realtime_load", {"sample_policy": "current"})]),
        )
        data = await run_turn(agent, "杨浦区 9 月 7 日 18 点的实时充电负荷是多少？", sid="rt-time")
        assert data["outputs"][0]["window"]["slot"] == 73
        assert ports.calls[-1]["filters"]["slot"] == 73 and ports.calls[-1]["filters"]["date"] == DAY
        ports.calls.clear()
        for idx, question in enumerate(
            ("长海路街道 9 月 6 日 18 点的预测负荷", "9月7日23:45 未来四窗的预测过载预警")
        ):
            result = await run_turn(build(ports), question, sid=f"fc-oor-{idx}")
            assert result["outputs"][0]["status"] == "out_of_range" and not ports.calls
            assert result["outputs"][0]["trace"] == []
            assert "覆盖" in result["answer"]

    asyncio.run(run())


def test_shortcut_grid_zero_and_null_are_different(ports):
    async def run():
        agent = build(ports)
        shortcut = await run_turn(agent, "网格 125_120 在 18 点的充电负荷是多少？", sid="g1")
        assert shortcut["outputs"][0]["table"]["rows"][0]["charge_load_kw"] > 0
        zero = await run_turn(agent, "网格 100_122 在 19 点 30 分的充电负荷是多少？", sid="g2")
        missing = await run_turn(agent, "网格 139_122 在 19 点 30 分的充电负荷是多少？", sid="g3")
        assert zero["outputs"][0]["status"] == "ok" and zero["outputs"][0]["table"]["rows"] == [{"charge_load_kw": 0}]
        assert missing["outputs"][0]["status"] == "empty" and "—" not in missing["answer"]
        assert not missing["outputs"][0]["table"]["rows"]
        agent = controlled_turns(ports, dict(tools=[("compare_realtime_load", {}),
                                                    ("analyze_forecast_risk", {})]))
        both = await run_turn(agent, "最新窗口与历史差多少？下一时段哪些网格可能过载？", sid="g4")
        ids = [o["result_id"] for o in both["outputs"]]
        assert len(ids) == 2 and len(set(ids)) == 2
        assert {"forecast", "realtime"} <= {e["expected_source"] for o in both["outputs"] for e in o["evidence"]}

    asyncio.run(run())
