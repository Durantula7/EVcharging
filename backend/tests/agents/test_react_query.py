"""Regression tests at the query subgraph boundary, using actual SQLite sample SQL."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from app.agents.llm import LLMCapability, LLMClient
from app.agents.local_ports import DAY, SamplePorts
from app.agents.query.graph import build_query_graph
from app.agents.query.sql import bind_generated_sql


@pytest.fixture()
def ports():
    db = SamplePorts()
    yield db
    db.db.close()


def run_query(ports, question, *, runtime=None, **task):
    config = {"ports": ports, "llm_client": LLMClient(enabled=False), **(runtime or {})}
    result = asyncio.run(build_query_graph().ainvoke(
        {"task": {"task_id": "A", "question": question, **task}, "turn_id": "turn"},
        config={"configurable": config},
    ))
    return result["evidence"]


@pytest.mark.parametrize("text,direction", [
    ("9 月 3 日至 5 日哪天充电量最高？", "DESC"),
    ("9月3日至9月5日哪天充电量最高？", "DESC"),
    ("只比较 9 月 3 日到 5 日，哪天最低？", "ASC"),
])
def test_daily_range_is_not_top_one(ports, text, direction):
    result = run_query(ports, text)
    expected = ports._rows("SELECT date, SUM(charge_load_kw)*.25 energy_kwh FROM dws_panel "
                           "WHERE date BETWEEN '2026-09-03' AND '2026-09-05' GROUP BY date ORDER BY date")
    assert result["status"] == "ok"
    assert [r["date"] for r in result["rows"]] == [r["date"] for r in expected]
    assert [r["energy_kwh"] for r in result["rows"]] == pytest.approx([r["energy_kwh"] for r in expected])
    assert result["semantic"]["query_spec"]["direction"] == direction
    assert result["window"]["date_range"] == ["2026-09-03", "2026-09-05"]
    assert "BETWEEN" in ports.calls[0]["sql"] and "2026-09" not in ports.calls[0]["sql"]
    assert ports._rows(result["sql"]) == result["rows"]


def test_model_supplied_full_range_does_not_override_explicit_single_day_answer(ports):
    spec = {"metric": "energy_kwh", "date_range": ["2026-09-01", DAY], "intent": "ranking",
            "direction": "DESC", "top_n": 1}
    result = run_query(ports, "2026-09-01至2026-09-07期间，哪天的电量最高？只报最高那一天。",
                       original_question="哪天的电量最高？只报最高那一天。", query_spec=spec)
    expected = ports._rows("SELECT date, SUM(charge_load_kw)*.25 energy_kwh "
                           "FROM dws_panel GROUP BY date ORDER BY energy_kwh DESC LIMIT 1")
    assert result["status"] == "ok" and result["coverage"]["missing_dates"] == []
    assert result["rows"] == expected
    # A model's Top 1 must not truncate a user-specified interval by itself.
    result = run_query(ports, "9月1日至7日哪天充电量最高？", query_spec=spec)
    assert result["status"] == "ok" and len(result["rows"]) == 7


@pytest.mark.parametrize("spec", [
    {"date": "2026-08-31"}, {"slot": 0}, {"slot": 97}, {"slot": "bad"},
    {"district": "未知区"}, {"street": "不存在街道"}, {"district": "闵行", "street": "长海路街道"},
    {"group_by": "bad"}, {"metric": "unknown_measure"}, {"top_n": 99},
    {"date_range": [DAY, "2026-09-08"]}, {"source": "fake"}, {"sql": "SELECT 1"},
])
def test_invalid_business_condition_cannot_be_dropped(ports, spec):
    result = run_query(ports, "全市充电量", query_spec=spec)
    assert not ports.calls
    assert result["error"] and result["status"] not in {"ok", "empty"}


@pytest.mark.parametrize("original,rewritten,spec", [
    ("9月3日全市电量", "全市电量", {"date": DAY}),
    ("8月31日全市电量", "9月7日全市电量", {}),
    ("杨浦的桩数", "浦东桩数", {}),
    ("浦东新区充电量前五车道", "浦东新区充电量", {"top_n": 3}),
    ("只用 HBase 查长海路街道前五天同期", "长海路街道同期", {"source": "mysql"}),
    ("只用 HBase 查长海路街道前五天同期", "长海路街道同期", {}),
    ("第 99 段的充电量", "充电量", {}),
    ("9 月 1 日到 8 日哪天最高", "哪天电量最高", {}),
])
def test_rewrites_cannot_change_user_constraints(ports, original, rewritten, spec):
    result = run_query(ports, rewritten, original_question=original, query_spec=spec)
    assert result["error"] and not ports.calls


def test_followup_structured_ranking_and_ordered_keys(ports):
    result = run_query(ports, "闵行区呢", query_spec={
        "intent": "rank", "metric": "充电量", "group_by": "street",
        "date": DAY, "direction": "DESC", "top_n": 5,
    })
    assert result["status"] == "ok"
    assert result["semantic"]["query_spec"]["intent"] == "ranking"
    assert "LIMIT 5" in result["sql"]
    assert all(r["district"] == "闵行区" and r["street"] for r in result["rows"])
    assert result["limitations"]
    first = run_query(ports, "全市充电量前五街镇")
    keys = [[r["district"], r["street"]] for r in first["rows"]]
    yesterday = run_query(ports, "它们昨天呢", query_spec={
        "metric": "energy_kwh", "street_keys": keys, "date": "2026-09-06",
    })
    assert [[r["district"], r["street"]] for r in yesterday["rows"]] == keys
    assert ports._rows(yesterday["sql"]) == yesterday["rows"]


def test_negated_district_does_not_become_comparison(ports):
    result = run_query(ports, "别看杨浦了，只给我浦东新区的桩数。")
    assert result["status"] == "ok"
    assert [r["district"] for r in result["rows"]] == ["浦东新区"]


def test_replacement_limit_is_not_a_conflicting_condition(ports):
    result = run_query(ports, "9月7日充电量前三行政区", original_question="回到刚才的排名，把前五改成前三。")
    assert result["status"] == "ok" and len(result["rows"]) == 3
    assert result["semantic"]["query_spec"]["top_n"] == 3


def test_threshold_and_multi_district_followups(ports):
    result = run_query(ports, "换成浦东", query_spec={
        "intent": "filter", "metric": "load_ratio", "threshold": .01, "op": ">", "count_of": "grid_id",
    })
    assert result["status"] == "ok"
    assert "grid_count" in result["rows"][0]
    assert set(ports.calls[0]["params"].values()) == {DAY, "浦东新区", .01}
    result = run_query(ports, "它们的充电量呢？", query_spec={"compare_districts": ["杨浦", "浦东"]})
    assert {r["district"] for r in result["rows"]} == {"浦东新区", "杨浦区"}
    assert "district" not in result["scope"] and "district" not in result["semantic"]["query_spec"]


def test_grid_group_as_count_target_is_not_a_second_grouping(ports):
    spec = {"metric": "load_ratio", "threshold": .01, "op": ">", "intent": "filter", "group_by": ["grid_id"]}
    result = run_query(ports, "杨浦区负载率超过1%的网格数量", original_question="杨浦区负载率超过 1% 的网格有几个？",
                       query_spec=spec)
    assert result["status"] == "ok" and len(result["rows"]) == 1
    assert result["semantic"]["query_spec"]["count_of"] == "grid_id"
    assert result["semantic"]["query_spec"]["group_by"] == []
    assert set(result["rows"][0]) == {"grid_count"}
    mismatch = run_query(ports, "杨浦区负载率超过1%的网格数量", query_spec={**spec, "group_by": ["district"]})
    assert mismatch["status"] != "ok" and len(ports.calls) == 1


@pytest.mark.parametrize("district", ["杨浦区", "浦东新区"])
def test_split_comparison_needs_all_original_districts_in_batch(ports, district):
    args = {"original_question": "浦东新区和杨浦区各有多少根充电桩？",
            "query_spec": {"metric": "pile_count", "district": district, "intent": "aggregate"}}
    for siblings in ([district], [district, "闵行区"], ["浦东新区", "杨浦区", "闵行区"]):
        reject = run_query(ports, f"{district}充电桩数量", sibling_districts=siblings, **args)
        assert reject["status"] != "ok" and not ports.calls
    result = run_query(ports, f"{district}充电桩数量", sibling_districts=["杨浦区", "浦东"], **args)
    assert result["status"] == "ok"
    assert result["scope"] == {"district": district}
    assert result["rows"] == [{"district": district, "pile_count": 199 if district == "杨浦区" else 7}]


@pytest.mark.parametrize("goal", ["history", "details"])
def test_same_slot_redundant_explicit_range_must_match_anchor_and_days(ports, goal):
    args = {"goal": goal, "window_ref": {"date": DAY, "slot": 79, "completed": True},
            "extra_params": {"days": 5}, "original_question": "长海路街道最新完整窗口负荷比前五天同期下降了吗？"}
    text = "杨浦区长海路街道 2026-09-07 19:30 及前五天同期的网格级充电负荷明细"
    spec = {"district": "杨浦区", "street": "长海路街道", "metric": "charge_load_kw", "slot": 79}
    for pair in (["2026-09-01", DAY], ["2026-09-02", "2026-09-06"]):
        reject = run_query(ports, text, query_spec={**spec, "date_range": pair}, **args)
        assert reject["status"] != "ok" and not ports.calls
    result = run_query(ports, text, query_spec={**spec, "date_range": ["2026-09-02", DAY]}, **args)
    assert result["status"] == "ok", result["error"]
    assert result["coverage"]["days"] == 6
    assert ports.calls[0]["params"]["start_date"] == "2026-09-02" and ports.calls[0]["params"]["end_date"] == DAY


@pytest.mark.parametrize("spec", [{"date": "2026-09-03"}, {"slot": 83}])
def test_forecast_does_not_overwrite_explicit_target_from_anchor(ports, spec):
    result = run_query(ports, "长海路街道下一时段预测负荷", goal="forecast", query_spec=spec,
                       window_ref={"date": DAY, "slot": 79, "completed": True})
    assert result["status"] != "ok" and not ports.calls


def test_generated_sql_requires_the_actual_district_list_even_without_single_district():
    spec = {"compare_districts": ["浦东新区", "杨浦区"]}
    sql = "SELECT district, energy_kwh FROM ads_district_supply WHERE district IN ('浦东新区','杨浦区')"
    _, params = bind_generated_sql(sql, spec)
    assert set(params.values()) == set(spec["compare_districts"])
    with pytest.raises(ValueError, match="多区"):
        bind_generated_sql("SELECT district, energy_kwh FROM ads_district_supply WHERE date IN ('2026-09-07')", spec)


def test_generated_sql_date_group_cannot_drop_explicit_date():
    with pytest.raises(ValueError, match="日期"):
        bind_generated_sql("SELECT date, SUM(energy_kwh) FROM ads_district_supply GROUP BY date", {"data_date": DAY})


@pytest.mark.parametrize("order", ["LIMIT 3", "ORDER BY energy_kwh DESC LIMIT 5", "ORDER BY energy_kwh ASC LIMIT 3"])
def test_generated_sql_cannot_change_limit_or_direction(order):
    spec = {"top_n": 3, "direction": "DESC"}
    sql = "SELECT district, energy_kwh FROM ads_district_supply "
    bind_generated_sql(sql + "ORDER BY energy_kwh DESC LIMIT 3", spec)
    with pytest.raises(ValueError, match="排名"):
        bind_generated_sql(sql + order, spec)


_POWER_BY_YEAR = ("SELECT build_year, SUM(rated_power_kw) AS total_power_kw FROM dim_pile_info "
                  "WHERE build_year > 0 GROUP BY build_year ORDER BY total_power_kw DESC LIMIT 1")


@pytest.mark.parametrize("metric", [None, "capacity_kw", "rated_power_kw", "charge_load_kw"])
def test_open_power_question_with_and_without_structured_plan(ports, metric):
    original = "哪个建成年份的充电桩总额定功率最大"
    task = "各建成年份充电桩额定总功率，找出最大年份"
    spec = {"metric": metric, "group_by": ["build_year"], "intent": "aggregate",
            "direction": "DESC", "top_n": 1} if metric else None
    llm = LLMClient(enabled=True, api_key="sk-test")
    cap = LLMCapability(probed=True, available=True, json_mode_supported=True, detail="mock")
    with patch("app.agents.query.strategies.probe_json_mode", AsyncMock(return_value=cap)), \
         patch("app.agents.query.strategies.generate_json", AsyncMock(return_value={"sql": _POWER_BY_YEAR})) as gen:
        args = {"original_question": original, "query_spec": spec}
        strict = run_query(ports, task, runtime={"llm_client": llm, "mode": "strict"}, **args)
        assert strict["status"] != "ok" and not gen.await_count
        result = run_query(ports, task, runtime={"llm_client": llm}, **args)
        if metric == "charge_load_kw":
            assert result["status"] != "ok" and not ports.calls and not gen.await_count
            assert "metric" in result["error"]
            return
        assert result["status"] == "ok", result["error"]
        assert result["strategy"] == "model_sql" and gen.await_count == 1 and len(ports.calls) == 1
        assert result["rows"] == ports._rows(_POWER_BY_YEAR)
        assert result["metric"] == "capacity_kw" and result["unit"] == "kW"
        assert 0 in ports.calls[0]["params"].values()


@pytest.mark.parametrize("src,target", [
    ("GROUP BY build_year", "GROUP BY station_id"),
    ("SUM(rated_power_kw)", "AVG(rated_power_kw)"),
    ("ORDER BY total_power_kw", "ORDER BY build_year"),
])
def test_open_sql_must_preserve_year_and_total_power(src, target):
    spec = {"metric": "capacity_kw", "group_by": ["build_year"], "top_n": 1}
    with pytest.raises(ValueError):
        bind_generated_sql(_POWER_BY_YEAR.replace(src, target), spec, "哪个建成年份充电桩总额定功率最大")


def test_open_sql_extremum_direction_when_model_omits_spec():
    with pytest.raises(ValueError, match="方向"):
        bind_generated_sql(_POWER_BY_YEAR.replace("DESC", "ASC"), {"metric": "capacity_kw"},
                           "哪个建成年份充电桩总额定功率最大")


def test_same_slot_history_does_not_change_comparison_length_or_guess_a_missing_window(ports):
    original = "这里刚结束的用电读数单列，再跟往常三日相同刻度比一比"
    args = {"goal": "history", "original_question": original, "window_ref": {"date": DAY, "slot": 79}}
    text = "长海路街道前 3 天同期充电功率"
    reject = run_query(ports, text, extra_params={"days": 5}, **args)
    assert reject["status"] != "ok" and not ports.calls
    reject = run_query(ports, text, goal="history", extra_params={"days": 3})
    assert reject["status"] != "ok" and not ports.calls
    result = run_query(ports, text, **args)
    assert result["status"] == "ok" and result["coverage"]["days"] == 4
    assert ports.calls[0]["params"]["start_date"] == "2026-09-04"


def test_strict_and_shared_sql_budget(ports):
    question = "按建成年份统计总额定功率"
    llm = LLMClient(enabled=True, api_key="sk-test")
    cap = LLMCapability(probed=True, available=True, json_mode_supported=True, detail="mock")
    budget = {"remaining": 1}
    with patch("app.agents.query.strategies.probe_json_mode", AsyncMock(return_value=cap)), \
         patch("app.agents.query.strategies.generate_json", AsyncMock(return_value={"sql": "DELETE FROM t"})) as gen:
        strict = run_query(ports, question, runtime={"llm_client": llm, "mode": "strict", "sql_budget": budget})
        assert strict["status"] != "ok" and not gen.await_count
        for _ in range(2):
            result = run_query(ports, question, runtime={"llm_client": llm, "sql_budget": budget})
            assert result["status"] != "ok"
        assert gen.await_count == 1 and budget["remaining"] == 0 and not ports.calls
