"""Local regressions for the planner/query boundary, with live SQLite aggregation."""
import asyncio
import sqlite3
from unittest.mock import AsyncMock

import pytest

from app.agents.local_ports import DAY, SamplePorts
from app.agents.query.executor import QueryExecutor
from app.agents.semantic.metrics import METRIC_REGISTRY, metric_capabilities


@pytest.fixture()
def ports():
    db = SamplePorts()
    yield db
    db.db.close()


def execute(db, question, **task):
    budget = {"remaining": 1}
    decide = AsyncMock()
    output = asyncio.run(QueryExecutor().ainvoke(
        {"task": {"question": question, "task_id": "Q1", **task}},
        config={"configurable": {"ports": db, "decide": decide, "sql_budget": budget}}
    ))
    assert not decide.await_count and budget["remaining"] == 1
    return output["evidence"]


def test_capabilities_expose_actual_public_business_metrics_only():
    text = metric_capabilities()
    assert len(text) < 550 and "dws_panel" not in text and "SUM(" not in text
    assert all(f"{key}={metric.label}" in text for key, metric in METRIC_REGISTRY.items())


@pytest.mark.parametrize("original,interval,length", [
    ("9月3日至9月5日哪天充电量最高？", ["2026-09-03", "2026-09-05"], 3),
    ("哪天的电量最高？只报最高那一天。", ["2026-09-01", DAY], 1),
    ("哪天的电量最高？只报最高那一天。", None, 1),
])
def test_day_ranking_infers_omitted_group_from_user_not_planner(ports, original, interval, length):
    task = dict(metric="energy_kwh", intent="ranking", top_n=1, direction="DESC")
    if interval:
        task["date_range"] = interval
    result = execute(ports, "全市每日充电量，找出最高的一天", original_question=original, query_spec=task)
    assert result["status"] == "ok", result["error"]
    assert result["semantic"]["query_spec"]["group_by"] == ["date"]
    assert len(result["rows"]) == length
    assert max(result["rows"], key=lambda r: r["energy_kwh"])["date"] == "2026-09-04"
    task["group_by"] = ["district"]
    wrong = execute(ports, "全市电量最高的区", original_question=original, query_spec=task)
    assert wrong["status"] != "ok" and len(ports.calls) == 1


def test_traffic_total_and_two_opposite_extrema_use_original_values(ports):
    # The default fixture has constant traffic. Give this test two unique extrema.
    fixture = sqlite3.connect(":memory:", check_same_thread=False)
    ports.db.backup(fixture)
    ports.db.close()
    fixture.row_factory = sqlite3.Row
    ports.db = fixture
    ports.db.execute("UPDATE dws_panel SET veh_count=veh_count+1 WHERE date=? AND slot=18", (DAY,))
    ports.db.execute("UPDATE dws_panel SET veh_count=0 WHERE date=? AND slot=7", (DAY,))
    ports.db.execute("PRAGMA query_only=ON")
    original = "9月7日全市车流量总计多少？最高和最低分别是哪个时段？"
    args = {"metric": "veh_count", "date": DAY}
    total = execute(ports, "9月7日全市车流量总计", original_question=original,
                    query_spec={**args, "intent": "aggregate"})
    assert total["rows"] == ports._rows("SELECT SUM(veh_count) veh_count FROM dws_panel WHERE date=?", (DAY,))
    for cue, direction, slot in (("最高", "DESC", 18), ("最低", "ASC", 7)):
        spec = {**args, "group_by": ["slot"], "intent": "ranking", "top_n": 1, "direction": direction}
        result = execute(ports, f"全市车流量{cue}的时段", original_question=original, query_spec=spec)
        assert result["status"] == "ok", result["error"]
        assert result["rows"] == ports._rows("SELECT slot,SUM(veh_count) veh_count FROM dws_panel "
                                             "WHERE date=? AND slot=? GROUP BY slot", (DAY, slot))
        assert result["unit"] == "辆" and result["semantic"]["query_spec"]["direction"] == direction
    assert len(ports.calls) == 3


@pytest.mark.parametrize("cue,direction", [("最高", "ASC"), ("最低", "DESC")])
def test_one_sided_or_rewritten_wrong_direction_is_still_rejected(ports, cue, direction):
    q = f"9月7日车流量{cue}是哪个时段"
    for original in (q, "9月7日车流量最高和最低分别是哪个时段"):
        result = execute(ports, q, original_question=original, query_spec={
            "metric": "veh_count", "group_by": ["slot"], "direction": direction, "top_n": 1,
        })
        assert result["status"] != "ok" and not ports.calls


def test_one_complete_series_can_ground_both_extrema_and_total(ports):
    q = "9月7日全市车流量总计多少？最高和最低分别是哪个时段？"
    result = execute(ports, q, original_question=q, query_spec={
        "metric": "veh_count", "date": DAY, "intent": "time", "group_by": ["slot"],
    })
    assert result["status"] == "ok", result["error"]
    assert [r["slot"] for r in result["rows"]] == list(range(1, 97))
    assert "top_n" not in result["semantic"]["query_spec"]
    assert sum(r["veh_count"] for r in result["rows"]) == ports.db.execute(
        "SELECT SUM(veh_count) FROM dws_panel WHERE date=?", (DAY,)
    ).fetchone()[0]
    assert len(ports.calls) == 1


def test_single_day_slot_series_with_two_measures_in_the_original(ports):
    q = "9月7日长海路街道分时充电负荷和缺测率，17:00到20:00"
    for metric, term in (("charge_load_kw", "充电负荷"), ("missing_rate", "缺测率")):
        result = execute(ports, f"长海路街道分时{term}", original_question=q, query_spec={
            "metric": metric, "intent": "time", "group_by": ["slot"],
        })
        assert result["status"] == "ok", result["error"]
        assert [r["slot"] for r in result["rows"]] == list(range(69, 81))
        assert "ORDER BY" in result["sql"] and result["rows"] == ports._rows(result["sql"])
    false = execute(ports, "长海路街道分时车流量", original_question=q,
                    query_spec={"metric": "veh_count", "intent": "time", "group_by": ["slot"]})
    assert false["status"] != "ok" and len(ports.calls) == 2


def test_driver_exception_does_not_leak_to_live_query_steps_or_trace(ports):
    from app.agents.hive.mysql_ro import SqlExecutionError

    ports.select = AsyncMock(side_effect=SqlExecutionError("Traceback (errno=1055) password=private-value"))
    state = asyncio.run(QueryExecutor().ainvoke(
        {"task": {"question": "9月7日全市车流量总计", "task_id": "Q1"}},
        config={"configurable": {"ports": ports}},
    ))
    assert "1055" in state["error"] and state["evidence"]["status"] != "ok"
    assert "private-value" not in str(state) and "Traceback" not in str(state)


@pytest.mark.parametrize("suffix,verified", [
    ("GROUP BY build_year ORDER BY capacity_kw DESC LIMIT 1", "DESC"),
    ("GROUP BY build_year ORDER BY SUM(rated_power_kw) ASC LIMIT 1", "ASC"),
    ("GROUP BY build_year ORDER BY capacity_kw DESC LIMIT 2", None),
    ("GROUP BY build_year ORDER BY build_year DESC LIMIT 1", None),
    ("GROUP BY build_year ORDER BY capacity_kw DESC, build_year LIMIT 1", None),
    ("GROUP BY build_year ORDER BY capacity_kw DESC LIMIT 1 OFFSET 1", None),
    ("GROUP BY build_year LIMIT 1", None),
])
def test_rank_receipt_comes_only_from_executed_aggregate_ast(ports, suffix, verified):
    question = "按建成年份统计充电桩额定功率"
    sql = "SELECT build_year, SUM(rated_power_kw) AS capacity_kw FROM dim_pile_info " + suffix
    fake = {"sql": sql, "explanation": "总功率排名第一", "ranked_by": {"field": "invented", "limit": 1}}
    result = asyncio.run(QueryExecutor().ainvoke(
        {"task": {"question": question, "task_id": "Q", "action": "submit_read_query"}},
        config={"configurable": {"ports": ports, "decide": AsyncMock(return_value=fake)}},
    ))["evidence"]
    assert result["status"] == "ok", result["error"]
    if verified:
        assert result["semantic"]["ranked_by"] == {"field": "capacity_kw", "direction": verified, "limit": 1}
    else:
        assert "ranked_by" not in result["semantic"]


def test_bounded_curve_uses_parameterized_sql_and_honors_explicit_source(ports):
    q = "9月7日长海路街道17:00到20:00的充电负荷曲线"
    args = {"goal": "curve", "query_spec": {"metric": "charge_load_kw", "date": DAY, "slot_window": [69, 80]}}
    result = execute(ports, q, original_question=q, source_hint="hbase", **args)
    assert result["status"] == "ok", result["error"]
    assert result["window"]["slot_window"] == [69, 80] and result["strategy"] == "semantic"
    assert [r["slot"] for r in result["rows"]] == list(range(69, 81))
    assert ports.calls[0]["port"] == "mysql" and "BETWEEN" in ports.calls[0]["sql"]
    reject = execute(ports, q, original_question="指定 HBase " + q, **args)
    assert reject["status"] != "ok" and len(ports.calls) == 1


@pytest.mark.parametrize("name,key", [("充电量", "energy_kwh"), ("车流量", "veh_count")])
def test_compound_user_request_with_rewritten_whole_day_series(ports, name, key):
    result = execute(ports, f"2026-09-07上海全市全天{name}合计，以及分时段最高和最低时段",
                     original_question=f"9月7号上海{name}全天加起来多少？最高和最低分别是几点？",
                     query_spec={"metric": key, "date": DAY, "group_by": ["slot"], "intent": "time"})
    assert result["status"] == "ok" and len(result["rows"]) == 96
    assert all(r[key] is not None and r["slot"] == i for i, r in enumerate(result["rows"], 1))


def test_generated_hbase_hints_do_not_force_unsupported_district_or_energy_curves(ports):
    # District charge-load curves now have a declared HBase projection; the hint
    # only enters cost routing. Street energy curves remain SQL-only.
    q = "9月7日杨浦区全天充电负荷曲线"
    result = execute(ports, q, original_question=q, goal="curve",
                     query_spec={"metric": "charge_load_kw", "group_by": ["slot"], "source": "hbase"})
    assert result["status"] == "ok", result["error"]
    assert not result["required_source"] and result["actual_source"] == "mock.hbase.district_15min"
    assert len(result["rows"]) == 96
    assert all(set(row) == {"slot", "charge_load_kw"} for row in result["rows"])

    q = "9月7日长海路街道全天充电量曲线"
    result = execute(ports, q, original_question=q, goal="curve",
                     query_spec={"metric": "energy_kwh", "group_by": ["slot"], "source": "hbase"})
    assert result["status"] == "ok", result["error"]
    assert not result["required_source"] and result["actual_source"] == "mock.mysql"
    assert len(result["rows"]) == 96 and all("energy_kwh" in row for row in result["rows"])


def test_hbase_hint_cannot_authorize_a_hidden_mysql_substitution(ports):
    real_scan = ports.street_scan

    async def fallback(*args, **kwargs):
        result = await real_scan(*args, **kwargs)
        result["source"] = "mock.mysql.street_15min"
        return result

    ports.street_scan = fallback
    q = "9月7日长海路街道全天充电负荷曲线"
    result = execute(ports, "用 HBase 查询" + q, original_question=q, goal="curve", source_hint="hbase")
    assert result["status"] == "unavailable" and result["error_kind"] == "source_mismatch"
    assert result["actual_source"] == "mock.mysql.street_15min" and not result["required_source"]
    assert result["metric"] == "charge_load_kw" and not result["rows"]
    for text, inherited in (("必须用 HBase " + q, None), ("改成7号", "hbase")):
        refused = execute(ports, q, original_question=text, goal="curve",
                          source_hint="hbase", inherited_source=inherited)
        assert refused["status"] == "unavailable" and refused["required_source"] == "hbase"
        assert not refused["rows"]


def test_metric_and_user_source_win_over_hbase_curve_routing(ports):
    q = "9月7日杨浦区长海路街道全天车流量曲线"
    result = execute(ports, q, original_question=q, source_hint="hbase",
                     query_spec={"metric": "veh_count", "group_by": ["slot"]})
    assert result["status"] == "ok" and not result["required_source"]
    assert len(result["rows"]) == 96 and all("veh_count" in row for row in result["rows"])
    assert ports.calls[0]["port"] == "mysql"
    rejected = execute(ports, q, original_question="只用 HBase 查" + q)
    assert rejected["status"] != "ok" and len(ports.calls) == 1


def test_direct_lookup_and_implicit_channels_obey_the_exclusions(ports):
    cases = [
        ("不要查询 HBase，9月7日长海路街道全天负荷曲线", dict(goal="curve", query_spec={"group_by": ["slot"]}), "mysql"),
        ("别查 MySQL，查最新负荷", dict(goal="latest"), None),
        ("不要走 MySQL，查9月7日杨浦区全天车流量曲线", dict(goal="curve", query_spec={"group_by": ["slot"]}), "hive"),
    ]
    for question, task, eligible in cases:
        ports.calls.clear()
        result = execute(ports, question, **task)
        if eligible is None:
            assert result["status"] != "ok" and not ports.calls
        else:
            assert [c["port"] for c in ports.calls] == [eligible]
            assert result["status"] == "ok" and len(result["rows"]) == 96


def test_excluded_hive_does_not_take_part_in_the_history_route(ports):
    result = execute(ports, "不要查询 Hive，查9月7日前五天同期负荷", goal="history",
                     window_ref={"date": DAY, "slot": 73}, extra_params={"days": 5, "metric": "charge_load_kw"})
    assert result["status"] == "ok" and result["required_source"] is None
    assert [c["port"] for c in ports.calls] == ["mysql"]


@pytest.mark.parametrize("where,keys", [
    ("杨浦区", ("杨浦区",)), ("长海路街道", ("杨浦区", "长海路街道")),
])
@pytest.mark.parametrize("metric,measure", [
    ("charge_load_kw", "充电负荷"), ("missing_rate", "缺测率"), ("veh_count", "车流量"),
])
def test_range_curves_at_district_and_street_grain(ports, where, keys, metric, measure):
    interval = ["2026-09-04", DAY]
    if metric == "veh_count":
        # Keep a nonzero legacy payload at a missing sample, and a real zero beside it.
        ports.db.execute("PRAGMA query_only=OFF")
        with ports.db:
            ports.db.execute("UPDATE dws_panel SET missing_vehicle=1 WHERE grid_id='100_122' AND date=? AND slot=73", (DAY,))
            ports.db.execute("UPDATE dws_panel SET veh_count=0 WHERE grid_id='101_122' AND date=? AND slot=73", (DAY,))
        ports.db.execute("PRAGMA query_only=ON")
    original = f"{where}9月7日17:00至20:00的{measure}曲线，和前三天同期比一比"
    spec = {"metric": metric, "intent": "time", "date_range": interval, "group_by": ["date", "slot"]}
    result = execute(ports, f"{where}的分时{measure}曲线", original_question=original, query_spec=spec)
    assert result["status"] == "ok", result["error"]
    expression = {"charge_load_kw": "SUM(CASE WHEN missing_power=0 THEN charge_load_kw END)",
                  "missing_rate": "SUM(missing_power)*1.0/COUNT(*)",
                  "veh_count": "SUM(CASE WHEN missing_vehicle=0 THEN veh_count END)"}[metric]
    coverage = ", COUNT(*) grid_count, SUM(missing_power) missing_count" if metric == "charge_load_kw" else ""
    scope = ("FROM dws_panel JOIN dim_grid USING(grid_id) WHERE date BETWEEN ? AND ? "
             "AND slot BETWEEN 69 AND 80 AND district=? " + ("AND street=? " if len(keys) == 2 else ""))
    sql = f"SELECT date,slot,{expression} {metric}{coverage} {scope}GROUP BY date,slot ORDER BY date,slot"
    expected = ports._rows(sql, (*interval, *keys))
    assert result["window"] == {"date_range": interval, "slot_window": [69, 80]}
    assert len(expected) == 48 and result["rows"] == expected
    replay = ports._rows(result["sql"])
    if metric == "veh_count":
        # Read receipts preserve sample counts without exposing them as plotted metrics.
        assert [{k: row[k] for k in ("date", "slot", metric)} for row in replay] == expected
        total = ports.db.execute("SELECT COUNT(*) " + scope, (*interval, *keys)).fetchone()[0]
        assert sum(row["_total_grid_slots"] for row in replay) == result["coverage"]["total_grid_slots"] == total
        assert sum(row["_observed_grid_slots"] for row in replay) == result["coverage"]["observed_grid_slots"] == total - 1
    else:
        assert replay == expected
    assert "ORDER BY" in result["sql"]
    if metric == "charge_load_kw":
        from app.agents.evidence.report import verify_and_build_output

        output = verify_and_build_output({"task_id": "Q1", "role": "query", "question": original},
                                         finding=None, relevant_evidence={"Q1": result})
        assert output["status"] == "ok" and output["facts"]["primary_metric"] == metric
        assert output["chart_spec"]["encoding"]["y"] == metric
        assert output["chart_spec"]["encoding"]["color"] == "date"
        assert result["coverage"]["missing_count"] == 4


def test_single_point_and_simple_day_load_stay_single_measure(ports):
    point = execute(ports, "9月7日18点全市充电负荷")
    assert set(point["rows"][0]) == {"charge_load_kw"}
    series = execute(ports, "9月7日杨浦区分时充电负荷曲线", query_spec={
        "metric": "charge_load_kw", "group_by": ["slot"], "intent": "time",
    })
    assert len(series["rows"]) == 96 and set(series["rows"][0]) == {"slot", "charge_load_kw"}


@pytest.mark.parametrize("original,interval", [
    ("9月7日与前3天同期充电负荷", ["2026-09-03", DAY]),
    ("9月7日与前3天同期充电负荷", ["2026-09-03", "2026-09-06"]),
    ("9月3日至5日充电负荷", ["2026-09-03", DAY]),
    ("9月3日充电负荷", ["2026-09-02", "2026-09-03"]),
    ("9月1日至7日全天分时充电负荷", ["2026-09-01", DAY]),
])
def test_invalid_or_oversized_range_does_not_execute(ports, original, interval):
    result = execute(ports, "长海路街道分时充电负荷曲线", original_question="长海路街道" + original,
                     query_spec={"metric": "charge_load_kw", "group_by": ["date", "slot"], "date_range": interval})
    assert result["status"] != "ok" and not ports.calls


def test_days_cannot_be_added_by_a_rewrite_to_expand_a_single_requested_day(ports):
    spec = {"metric": "charge_load_kw", "date": DAY, "days": 3, "group_by": ["date", "slot"],
            "slot_window": [69, 80]}
    q = "长海路街道9月7日分时充电负荷"
    denied = execute(ports, q + "和前三天同期", original_question=q, query_spec=spec)
    assert denied["status"] != "ok" and not ports.calls
    allowed = execute(ports, q, original_question=q + "跟前三日同期比较", query_spec=spec)
    assert allowed["status"] == "ok", allowed["error"]
    assert allowed["window"]["date_range"] == ["2026-09-04", DAY] and len(allowed["rows"]) == 48


@pytest.mark.parametrize("original,inherited,allowed", [
    ("浦东新区充电量前五车道", None, False),
    ("杨浦区呢", ["2026-09-03", DAY], False),
    ("杨浦区呢", ["2026-09-01", DAY], True),
    ("杨浦区整周充电量前五街镇", None, True),
    ("杨浦区期间累计充电量前五街道", None, True),
    ("杨浦区过去七天电量排名前五的街镇", None, True),
])
def test_undated_ranking_cannot_silently_expand_to_a_week(ports, original, inherited, allowed):
    district = "浦东新区" if "浦东" in original else "杨浦区"
    spec = {"metric": "energy_kwh", "date_range": ["2026-09-01", DAY], "group_by": ["district", "street"],
            "intent": "ranking", "top_n": 5, "district": district, "direction": "DESC"}
    result = execute(ports, f"9月1日至7日{district}电量最高的五个街镇", original_question=original,
                     inherited_date_range=inherited, query_spec=spec)
    if allowed:
        assert result["status"] == "ok", result["error"]
        assert result["window"]["date_range"] == spec["date_range"] and len(ports.calls) == 1
    else:
        assert result["status"] == "insufficient" and "context_date" in result["error"]
        assert not ports.calls
