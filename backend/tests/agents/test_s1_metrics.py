"""Isolated calculation fixtures for the data layer. No service, file or model access."""
import asyncio
from contextlib import contextmanager
from unittest.mock import AsyncMock

import pytest

from app.agents.business import run_business
from app.agents.data_agent import run_data
from app.agents.guard import validate_sql_ast
from app.agents.local_ports import DAY, SamplePorts
from app.agents.query.conditions import parse_source_policy, standard_spec
from app.agents.query.sql import bind_generated_sql
from app.agents.semantic.compiler import compile_queryspec
from app.agents.settings import AgentSettings
from app.agents.tools import build_default_tool_registry
from app.services.history import HistoryService


WEEK = ["2026-09-01", DAY]


@pytest.fixture
def ports():
    p = SamplePorts()
    assert all(not r["file"] for r in p.db.execute("PRAGMA database_list"))
    try:
        yield p
    finally:
        p.db.close()


@contextmanager
def change_fixture(ports):
    ports.db.execute("PRAGMA query_only=OFF")
    try:
        with ports.db:
            yield ports.db
    finally:
        ports.db.execute("PRAGMA query_only=ON")


def ask(ports, question, metric, **conditions):
    call = {"tool": "query_standard_metric", "arguments": {"metric": metric, **conditions}}
    result = asyncio.run(run_data({"objective": question}, {"ports": ports, "decide": AsyncMock(return_value=call)}))
    return result[0]


def compiled_rows(ports, **conditions):
    compiled = compile_queryspec(standard_spec(conditions, DAY))
    assert validate_sql_ast(compiled.sql).allowed and validate_sql_ast(compiled.display_sql).allowed
    return ports._rows(compiled.sql, compiled.params)


def test_six_original_counterexamples_and_scope(ports):
    for metric, label, expected in [
        ("pile_count", "充电桩数量", 250),
        ("capacity_kw", "额定总容量", 37200),
        ("avg_charge_load_kw", "日均充电负荷", 2788.21875),
        ("avg_veh_count", "日均车流量", 1785),
    ]:
        ev = ask(ports, "9月1日至9月7日全市" + label, metric)
        assert ev["rows"] == [{metric: pytest.approx(expected)}], ev.get("error")
        assert ev["window"]["date_range"] == WEEK
    ev = ask(ports, "9月7日杨浦区峰值负荷是多少？", "peak_load_kw")
    assert ev["rows"] == [{"date": DAY, "slot": 79, "peak_load_kw": pytest.approx(4848.1)}]
    for q, metric, value, expected in [
        ("9月7日杨浦区全天累计车流量超过1000的网格有多少个？", "veh_count", 1000, 40),
        ("9月1日至9月7日杨浦区累计充电量超过5000kWh的网格有几个？", "energy_kwh", 5000, 41),
    ]:
        ev = ask(ports, q, metric, intent="filter", count_of="grid_id", op=">", threshold=value)
        assert ev["rows"] == [{"grid_count": expected}], ev.get("error")
        assert "HAVING SUM(" in ev["sql"] and ev["semantic"]["query_spec"]["threshold_scope"] == "cumulative"


def test_window_coverage_and_ties_include_real_zero(ports):
    question = "9月1日至9月7日全市车流量最高和最低的时段分别是？"
    common = dict(intent="ranking", group_by=["date", "slot"], top_n=1)
    high = ask(ports, question, "veh_count", **common, direction="DESC")
    assert high["coverage"]["tie_count"] == high["coverage"]["observed_windows"] == 672
    assert high["rows"][0]["date"] == WEEK[0] and high["rows"][0]["slot"] == 1
    with change_fixture(ports) as db:
        db.execute("UPDATE dws_panel SET veh_count=0 WHERE date=? AND slot=95", (DAY,))
    low = ask(ports, question, "veh_count", **common, direction="ASC")
    assert low["rows"] == [{"date": DAY, "slot": 95, "veh_count": 0}]
    assert low["coverage"]["tie_count"] == 1
    with change_fixture(ports) as db:
        db.execute("DELETE FROM dws_panel WHERE date=? AND slot=96", (DAY,))
    incomplete = ask(ports, question, "veh_count", **common, direction="ASC")
    assert incomplete["status"] != "ok" and "671/672" in incomplete["error"]


def test_quantifiers_missing_date_boundary_and_threshold_equality(ports):
    with change_fixture(ports) as db:
        db.execute("DELETE FROM ads_grid_heatmap")
        db.executemany(
            "INSERT INTO ads_grid_heatmap (date,grid_id,energy_kwh,valid_slots) VALUES(?,?,?,?)",
            [("2026-09-01", "a", 5, 96), (DAY, "a", 6, 96),
             ("2026-09-01", "b", 11, 96), (DAY, "b", 0, 0),
             ("2026-09-01", "c", 10, 96), (DAY, "c", 10, 96),
             ("2026-09-01", "d", 11, 96), ("2026-09-02", "d", 11, 96)],
        )
    common = dict(metric="energy_kwh", count_of="grid_id", threshold=10, op=">", date_range=WEEK)

    def count(quantifier, **changes):
        return compiled_rows(ports, threshold_scope=quantifier, **{**common, **changes})[0]["grid_count"]

    assert count("cumulative") == 4
    assert count("any_day") == 2
    assert count("any_day", op=">=") == 3
    assert count("all_days") == 0
    assert count("all_days", date_range=[WEEK[0], "2026-09-02"]) == 1
    assert count("any_day", op="<") == 1  # all-missing zero excluded
    for phrase, expected in [("每天", 0), ("任一天", 2), ("累计", 4)]:
        ev = ask(ports, f"9月1日到9月7日{phrase}充电量超过10的网格有几个？", "energy_kwh",
                 threshold=10, op=">", count_of="grid_id", intent="filter")
        assert ev["rows"] == [{"grid_count": expected}], ev.get("error")


def test_percentage_symbol_parity_includes_exact_threshold_only_when_requested(ports):
    from app.agents.data_agent import local_conditions

    with change_fixture(ports) as db:
        db.execute("DELETE FROM ads_grid_heatmap")
        db.executemany(
            "INSERT INTO ads_grid_heatmap (date,grid_id,load_ratio,valid_slots) VALUES(?,?,?,?)",
            [(DAY, "a", .009, 96), (DAY, "b", .01, 96), (DAY, "c", .011, 96), (DAY, "d", .01, 0)],
        )
    for word, operator, count in (("超过", ">", 1), ("≥", ">=", 2), ("不低于", ">=", 2),
                                  ("≤", "<=", 2), ("＜", "<", 1)):
        conditions = local_conditions(f"{DAY} 全市负载率{word}1%的网格有几个")
        assert conditions["op"] == operator and conditions["threshold"] == .01
        assert compiled_rows(ports, **conditions) == [{"grid_count": count}]


def test_interval_summary_and_deliberate_daily_group_are_distinct(ports):
    for text, expected in [("日均负载率是多少", 1), ("每天的日均负载率走势", 7)]:
        ev = ask(ports, f"9月1日到9月7日杨浦区{text}？", "load_ratio",
                 date_range=WEEK, district="杨浦区", group_by=["date"], intent="time")
        assert len(ev["rows"]) == expected
    text = "9月1日到9月7日全市车流量的总量与最高或最低时段"
    ev = ask(ports, text, "veh_count", date_range=WEEK, group_by=["date"], intent="time")
    assert len(ev["rows"]) == 1 and ev["coverage"]["observed_windows"] == 672


def test_compound_extrema_only_bind_requested_siblings():
    from app.agents.conversation.delivery import explicit_outputs

    for terms in ("最高或最低", "最低或者最高", "最大或最小"):
        assert [g.op for g in explicit_outputs(f"全市车流量总量及{terms}时段")] == ["sum", "argmax", "argmin"]
    for q in ("车流量总量及最高或最低时段任选", "车流量总量及最高或最低时段二选一", "若车流量总量不足再查最高或最低时段",
              "车流量总量或最低时段", "车流量总量或电量最高时段"):
        assert not explicit_outputs(q)


def test_complete_statistical_reply_is_not_duplicated_or_marked_incomplete():
    from app.agents.conversation.delivery import complete_reply, explicit_outputs

    goals = explicit_outputs("2026-09-07 全市车流量的总量与最高/最低时段")
    proofs = ["全市 2026-09-07 车流量合计 2,700 辆。", "2026-09-07 车流量最高 14:00（第 57 段）155 辆。",
              "2026-09-07 车流量最低 02:30（第 11 段）5 辆。"]
    facts = dict(zip(goals, proofs, strict=True))
    summary = "全市 2026-09-07 车流量\n总量 2700 辆\n最高 14:00（第57段），155辆\n最低 02:30（第11段），5辆"
    assert complete_reply(summary, facts) == summary
    assert complete_reply(summary + "非完整全天（complete_day=false）", facts) == "\n".join(proofs)
    assert complete_reply(summary.split("最低")[0], facts).endswith(proofs[-1])


def test_energy_half_up_display_keeps_raw_measurement():
    from app.agents.evidence.report import _format_value

    assert _format_value(495763.025, "kWh") == "495,763.03 kWh"
    assert _format_value(61436.47499999995, "kWh") == "61,436.48 kWh"
    assert _format_value(61436.4749, "kWh") == "61,436.47 kWh"


def test_push_down_reduces_a_planners_intermediate_curve_only(ports):
    from app.agents.data_agent.agent import _reduce_intermediate_series
    from app.agents.lexicon import extract_slots

    q = "9月1日到9月7日全市充电负荷最高的时段"
    proposal = dict(metric="charge_load_kw", intent="time", group_by=["date","slot"], date_range=WEEK)
    series = dict(tool="query_standard_metric", arguments=proposal)
    ev = ask(ports, q, **proposal)
    assert ev["status"] == "ok" and len(ev["rows"]) == 1 and ev["coverage"]["observed_windows"] == 672
    assert ev["semantic"]["query_spec"]["direction"] == "DESC"
    for original, task in [
        (q + "，并给出逐时段明细", series),
        (q + "，同时给我曲线", series),
        (q.replace("的时段","的10个时段"), series),
        (q, dict(series, checks=[{"id":"curve"}])),
        (q, dict(series, arguments=dict(proposal,district="杨浦区"))),
        (q, dict(series, arguments=dict(proposal,metric="veh_count"))),
        (q, dict(series, arguments=dict(proposal,intent="ranking",direction="ASC",top_n=1))),
    ]:
        plan = [task]
        assert _reduce_intermediate_series(plan, {"date_range":WEEK}, original, extract_slots(original)) == plan


def test_injected_audits_do_not_change_power_missing_rate(ports):
    before = compiled_rows(ports, metric="missing_rate", date_range=WEEK)
    with change_fixture(ports) as db:
        for name in ("capacity_diff_ratio", "vehicle_duplicate_rows"):
            db.execute("INSERT INTO ads_quality (date,metric_key,numerator,denominator) VALUES (?,?,99,100)", (DAY, name))
    after = compiled_rows(ports, metric="missing_rate", date_range=WEEK)
    assert before == after
    assert round(after[0]["missing_rate"] * 100, 2) == 0.02


def test_nested_count_binds_input_metric_and_aggregate_stage(ports):
    sql = """SELECT COUNT(*) AS grid_count FROM (
        SELECT h.grid_id, SUM(h.energy_kwh) AS kwh FROM ads_grid_heatmap h
        JOIN dim_grid d ON d.grid_id=h.grid_id
        WHERE h.date BETWEEN '2026-09-01' AND '2026-09-07' AND d.district='杨浦区'
        GROUP BY h.grid_id HAVING kwh > 5000) eligible LIMIT 1"""
    question = "杨浦区累计充电量超过5000的网格"
    args = dict(metric="energy_kwh", count_of="grid_id", threshold=5000, op=">", date_range=WEEK, district="杨浦区")
    direct = sql.replace(", SUM(h.energy_kwh) AS kwh", "").replace("HAVING kwh", "HAVING SUM(h.energy_kwh)")
    for good in (sql, direct):
        assert validate_sql_ast(good).allowed
        bound, params = bind_generated_sql(good, args, question)
        assert DAY not in bound and ports._rows(bound, params) == [{"grid_count": 41}]
    for bad in (sql.replace("energy_kwh", "pile_count"), sql.replace("SUM", "MAX"),
                sql.replace("GROUP BY h.grid_id", "GROUP BY h.grid_id,h.date"),
                sql.replace("GROUP BY h.grid_id HAVING kwh", "AND h.energy_kwh")):
        with pytest.raises(ValueError):
            bind_generated_sql(bad, args, question)
    with pytest.raises(ValueError):
        bind_generated_sql(direct, {**args, "metric": "veh_count"}, "杨浦区累计车流超过5000的网格")


def test_original_question_keeps_distinct_scopes_and_sources(ports):
    q = "9月7日18时杨浦区充电负荷是多少？9月6日全市充电量又是多少？"
    a = ask(ports, q, "charge_load_kw", district="杨浦区", date=DAY, slot=73)
    b = ask(ports, q, "energy_kwh", date="2026-09-06")
    assert a["status"] == b["status"] == "ok"
    assert a["window"]["slot"] == 73 and b["scope"] == {}
    assert a["rows"][0].items() >= {"district": "杨浦区", "slot": 73, "date": DAY}.items()
    for metric, wrong in [("charge_load_kw", {"date": "2026-09-06"}), ("energy_kwh", {"district": "杨浦区"})]:
        assert ask(ports, q, metric, **wrong)["status"] != "ok"
    assert len(ports.calls) == 2
    assert parse_source_policy("不要查询 Hive、HBase，用 MySQL 读取") == {
        "required": "mysql", "exclude": ["hbase", "hive"],
    }


def test_fixed_point_projects_its_own_dimensions_and_plain_stock_stays_scalar(ports):
    ev = ask(ports, "9月7日18:00杨浦区负荷是多少？", "charge_load_kw", group_by=["date", "slot"])
    assert len(ev["rows"]) == 1
    assert set(ev["rows"][0]) == {"date", "slot", "district", "charge_load_kw"}
    n, valid = ports.db.execute(
        "SELECT COUNT(*),COUNT(CASE WHEN missing_power=0 THEN charge_load_kw END) "
        "FROM dws_panel JOIN dim_grid USING(grid_id) WHERE district=? AND date=? AND slot=?",
        ("杨浦区", DAY, 73),
    ).fetchone()
    assert ev["coverage"]["observed_count"] == valid
    assert ev["coverage"]["expected_count"] == n
    street = ask(ports, "9月7日18时长海路街道充电负荷是多少？", "charge_load_kw")
    row = street["rows"][0]
    assert (row["date"], row["slot"], row["district"], row["street"]) == (DAY, 73, "杨浦区", "长海路街道")
    assert ask(ports, "全市有多少充电桩？", "pile_count")["rows"] == [{"pile_count": 250}]


def test_fault_window_denominators_share_actual_slot_query(ports):
    cfg = dict(turn_id="t", ports=ports, tools=build_default_tool_registry(ports),
               settings=AgentSettings(_env_file=None, llm_enabled=False), window_cache={})
    with change_fixture(ports) as db:
        db.execute("UPDATE ads_quality SET numerator=9, denominator=624 WHERE date=?", (DAY,))
    args = {"objective": "全市网侧诊断", "scope": {"date": DAY, "slot_window": [69, 80]}}
    result = asyncio.run(run_business("diagnose_fault_window", args, cfg))[0]
    facts = result["finding"]["facts"]
    assert len(ports.calls) == 4 and facts["fault_window_total_positions"] == 612
    assert facts["fault_window_full_positions"] == facts["full_observed_positions"] == 624
    assert facts["full_grid_missing_rate_pct"] == 0.48
    assert facts["full_observed_missing_rate_pct"] == 1.44
    assert facts["top_missing_districts"] == facts["district_ranking"][:3]
    args["scope"]["slot_window"] = [70, 71]
    other = asyncio.run(run_business("diagnose_fault_window", args, {**cfg, "window_cache": {}}))[0]
    assert "full_observed_missing_rate_pct" not in other["finding"]["facts"]


def test_p1_p2_assets_and_district_means(ports):
    class LocalHistory:
        def fetch_all(self, sql, params):
            return ports._rows(sql.replace("%s", "?"), params)

    history = HistoryService(repo=LocalHistory())
    with change_fixture(ports) as db:
        # Retire one pile. MAX across dates would report the pre-retirement value.
        db.execute("UPDATE ads_grid_heatmap SET pile_count=pile_count-1 WHERE date=? AND grid_id='100_122'", (DAY,))
        db.execute("UPDATE ads_district_supply SET pile_count=pile_count-1 WHERE date=? AND district='杨浦区'", (DAY,))
        db.execute("UPDATE dws_panel SET veh_count=NULL WHERE date=? AND slot=1 AND grid_id='100_122'", (DAY,))
    for metric in ("pile_count", "avg_veh_count", "avg_charge_load_kw"):
        values = compiled_rows(ports, metric=metric, date_range=WEEK, district="杨浦区")
        result = history.get_heatmap(date=DAY, metric=metric, from_date=WEEK[0], to_date=DAY, slot=0, mode="district")
        district = next(row for row in result["points"] if row["district"] == "杨浦区")
        assert district["value"] == pytest.approx(values[0][metric])
