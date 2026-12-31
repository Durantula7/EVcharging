"""Delegation, isolation, scope, source and retry invariants using actual local data."""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.agents.data_agent import run_data
from app.agents.guard import validate_sql_ast
from app.agents.hive.mysql_ro import AgentPorts
from app.agents.local_ports import DAY, SamplePorts
from app.agents.query.conditions import parse_source_policy, requested_partition
from app.agents.query.sql import bind_generated_sql
from app.agents.query.strategies import inspect_coverage_node
from app.agents.runtime.execution import Access, AuthorizedPorts, Budget, SourceConstraint
from app.agents.settings import AgentSettings


@pytest.fixture()
def db():
    db = SamplePorts()
    yield db
    db.db.close()


def action(tool="query_standard_metric", **args):
    return {"tool": tool, "arguments": args}


def run(db, args, *responses, **extra):
    decide = AsyncMock(side_effect=responses)
    cfg = {"ports": db, **extra}
    if responses:
        cfg["decide"] = decide
    results = asyncio.run(run_data(args, cfg))
    return results[0], [c.args[2] for c in decide.await_args_list]


DAILY_RANK = "9月1日至7日，每天充电量前三的街道"
DAILY_PLAN = dict(metric="energy_kwh", intent="ranking", direction="DESC", top_n=3,
                  partition_by=["date"], group_by=["date", "district", "street"])


def test_original_daily_request_corrects_global_plan_before_read(db):
    args = {"objective": "9月1日至7日充电量最高的街道", "original_question": DAILY_RANK}
    global_plan = action(metric="energy_kwh", intent="ranking", top_n=3, group_by=["district", "street"])
    result, calls = run(db, args, global_plan, action(**DAILY_PLAN))
    assert calls == ["data_plan", "data_plan"] and len(db.calls) == 1
    assert result["status"] == "ok" and len(result["rows"]) == 21
    assert result["semantic"]["query_spec"] == {**DAILY_PLAN, "date_range": ["2026-09-01", DAY]}
    assert [row["group_rank"] for row in result["rows"]] == [1, 2, 3] * 7
    assert not result["coverage"]["short_groups"]


def test_district_rank_reports_each_short_or_empty_group(db):
    result, _ = run(db, {"objective": "9月7日各区充电量最高的两个网格"})
    counts = result["coverage"]["group_counts"]
    assert result["status"] == "ok" and len(counts) == 16
    assert counts["杨浦区"] == 2 and counts["嘉定区"] == 1 and counts["虹口区"] == 0
    assert result["coverage"]["short_groups"] == {k: v for k, v in counts.items() if v < 2}
    assert result["coverage"]["missing_groups"] == [k for k, v in counts.items() if not v]
    assert sum(counts.values()) == len(result["rows"]) > 2


@pytest.mark.parametrize("bad", [
    {"partition_by": invalid} for invalid in (None, [], "date", ["district"], ["date", "district"])
] + [{"group_by": ["date", "street"]}, {"group_by": ["date", "grid_id"]},
     {"top_n": 1}, {"top_n": 21}, {"intent": "aggregate"}])
def test_invalid_partition_or_unrepaired_global_plan_performs_no_read(db, bad):
    plan = action(**{**DAILY_PLAN, **bad})
    result, calls = run(db, {"objective": DAILY_RANK}, plan, plan)
    assert result["status"] == "insufficient" and not db.calls and calls == ["data_plan"] * 2


@pytest.mark.parametrize("text", [DAILY_RANK.replace("前三", "前21"), "每天每区充电量前三的网格"])
def test_unsupported_limits_and_nested_partitions_are_not_silently_reduced(db, text):
    result, _ = run(db, {"objective": text})
    assert result["status"] == "insufficient" and not db.calls


@pytest.mark.parametrize("text", ["各区网格数量最多的三个区", "按日均车流量选出前五的网格", "每天长海路街道的充电量，哪天最高"])
def test_global_ranking_is_not_partitioned(text):
    assert not requested_partition(text)


def _rank_evidence(rows, *, truncated=False):
    spec = dict(DAILY_PLAN, date_range=["2026-09-01", "2026-09-02"])
    return inspect_coverage_node({
        "semantic_summary": {"query_spec": spec}, "metric": "energy_kwh", "strategy": "semantic",
        "tool_result": {"truncated": truncated}, "rows": rows,
    }, {})["evidence"]


FIRST = dict(date="2026-09-01", district="杨浦区", street="长海路街道", energy_kwh=8, group_rank=1)


def test_absent_days_and_wholly_empty_rank_are_counted():
    assert _rank_evidence([FIRST])["coverage"]["short_groups"] == {"2026-09-01": 1, "2026-09-02": 0}
    empty = _rank_evidence([])
    assert empty["status"] == "empty" and empty["coverage"]["missing_groups"] == ["2026-09-01", "2026-09-02"]
    assert _rank_evidence([FIRST], truncated=True)["error_code"] == "INVALID_RESULT"


@pytest.mark.parametrize("bad", [
    {"date": DAY}, {"district": "未知区"}, {"street": ""}, {"street": "长海路街道"},
    {"group_rank": 1}, {"group_rank": "2"}, {"group_rank": 3}, {"energy_kwh": 9},
    {"energy_kwh": float("nan")}, {"energy_kwh": None}, {"energy_kwh": True}, {"energy_kwh": 8},
])
def test_unverified_group_keys_ranks_and_values_are_never_delivered(bad):
    second = dict(FIRST, group_rank=2, street="五角场街道", energy_kwh=5)
    result = _rank_evidence([FIRST, {**second, **bad}])
    assert result["error_code"] == "INVALID_RESULT" and not result["rows"]


@pytest.mark.parametrize("text,expected,excluded", [
    ("不用 HBase，查看全市充电量", None, ["hbase"]),
    ("别用 HBase，用 MySQL 查", "mysql", ["hbase"]),
    ("只使用 Hive，不要再访问 MySQL", "hive", ["mysql"]),
    ("排除 HBase、Hive，使用 mysql", "mysql", ["hbase", "hive"]),
    ("用 HBase 查长海路街道日汇总", "hbase", []),
    ("Hive 和 MySQL 有什么区别？", None, []),
    ("为什么要用 Hive 和 MySQL？", None, []),
    ("Hive、HBase 都不要用，只查 MySQL", "mysql", ["hbase", "hive"]),
])
def test_source_constraints(text, expected, excluded):
    assert parse_source_policy(text) == {"required": expected, "exclude": excluded}


def test_preference_reaches_the_reader_without_becoming_a_requirement(db):
    question = "优先用 Hive 查全市桩数，不行再用 MySQL"
    assert parse_source_policy(question) == {"required": None, "preferred": "hive", "exclude": []}
    result, _ = run(db, {"objective": question}, action(metric="pile_count"))
    assert result["status"] == "ok" and result["required_source"] is None
    assert [c["port"] for c in db.calls] == ["hive"]


def test_only_a_host_binding_can_supersede_a_direct_source_instruction(db):
    args = {"objective": "用 Hive 查全市桩数", "source": {"required": "mysql"}}
    result, _ = run(db, args, action(metric="pile_count"))
    assert result["status"] == "insufficient" and not db.calls
    result, _ = run(db, args, action(metric="pile_count"), bound_source=SourceConstraint(required="mysql"))
    assert result["status"] == "ok" and result["required_source"] == "mysql"
    assert [c["port"] for c in db.calls] == ["mysql"]


@pytest.mark.parametrize("bad", [
    action(metric="energy_kwh", sql="SELECT pile_id FROM dim_pile_info"),
    action(metric="energy_kwh", district="闵行区"),
    action(metric="energy_kwh", date="2026-09-06"),
    action(metric="energy_kwh", limit=1000),
    action(metric="energy_kwh", street_keys=[["杨浦区", "长海路街道"]]),
    action("lookup_hbase", lookup_type="street_daily"),
    action("submit_read_query", sql="SELECT pile_id FROM dim_pile_info"),
    action("run_python"),
    {"tool": "submit_read_query", "arguments": {}, "sql": "SELECT 1"},
])
def test_untrusted_actions_cannot_override_delegation_or_pass_executable_sql(db, bad):
    result, calls = run(db, {"objective": "查询日电量", "scope": {"district": "杨浦区", "date": DAY},
                             "source": {"exclude": ["hbase"]}}, bad)
    assert result["status"] == "insufficient"
    assert not db.calls and calls == ["data_plan"]


def test_explicit_source_and_negation_cover_actual_reads(db):
    result, calls = run(db, {"objective": "别用 HBase，用 MySQL 查长海路街道 9 月 7 日充电量"},
                        action(metric="energy_kwh", district="杨浦区", street="长海路街道", date=DAY))
    assert result["status"] == "ok" and calls == ["data_plan"]
    assert [c["port"] for c in db.calls] == ["mysql"]
    db.calls.clear()
    result, _ = run(db, {"objective": "用 Hive 查询 9 月 7 日充电量"}, action(metric="energy_kwh", date=DAY))
    assert result["required_source"] == "hive" and [c["port"] for c in db.calls] == ["hive"]
    db.calls.clear()
    result, _ = run(db, {"objective": "用 HBase 统计全市桩数"}, action(metric="pile_count"))
    assert result["status"] == "insufficient" and not db.calls


@pytest.mark.parametrize("method", ["query_standard_metric", "lookup_hbase"])
def test_optional_blank_location_fields_keep_the_delegated_street_curve(db, method):
    req = {"objective": "把长海路街道七号全天每一刻钟的充电功率画成折线",
           "scope": {"district": "杨浦区", "street": "长海路街道", "date": DAY, "grid_id": ""}}
    plan = action(method, district="", street="  ", grid_id="", metric="charge_load_kw")
    if method == "lookup_hbase":
        plan["arguments"]["lookup_type"] = "street_15min"
    else:
        plan["arguments"].update(intent="time", group_by=["slot"])
    result, _ = run(db, req, plan)
    assert result["status"] == "ok", result["error"]
    assert result["scope"] == {"district": "杨浦区", "street": "长海路街道"}
    assert result["window"]["date"] == DAY
    assert [row["slot"] for row in result["rows"]] == list(range(1, 97))
    assert len(db.calls) == 1


@pytest.mark.parametrize("invalid", ["网格", "null", "125", "125_", "125-120", 0, [], False])
def test_invalid_grid_is_not_discarded_as_blank(db, invalid):
    req = {"objective": "按网格查负荷", "scope": {"date": DAY}}
    ev, _ = run(db, req, action(metric="charge_load_kw", slot=73, grid_id=invalid))
    assert ev["status"] == "insufficient" and not db.calls


@pytest.mark.parametrize("source", [{"required": "hbase"}, {"exclude": ["mysql"]}, {}])
def test_disabled_hbase_never_issues_its_own_mysql_read(db, source):
    settings = AgentSettings(_env_file=None, hbase_enabled=False, llm_enabled=False)
    physical = AgentPorts(settings)
    physical.select = AsyncMock(side_effect=db.select)
    physical._run_guarded_sql = AsyncMock(side_effect=AssertionError("unbudgeted driver call"))
    budget = Budget(Access("session", "turn"), settings, {"reads": 0}, time.monotonic() + 10)
    authorized = AuthorizedPorts(physical, budget, SourceConstraint(**source), "read")
    req = {"objective": "街道日电量", "scope": {"district": "杨浦区", "street": "长海路街道", "date": DAY},
           "source": source}
    ev, _ = run(authorized, req, action("lookup_hbase", lookup_type="street_daily"))
    if source:
        assert ev["status"] == "unavailable" and not db.calls
        if source.get("required") == "hbase":
            assert ev["error_kind"] == "disabled"
        else:
            assert budget.usage["reads"] == 0
        physical.select.assert_not_awaited()
    else:
        assert ev["status"] == "ok" and ev["trace"]["engine"] == "mysql"
        assert ev["actual_source"] == "mock.mysql" and "ads_street_daily" in ev["sql"]
        assert budget.usage["reads"] == 1
        assert ev["trace"]["read_id"] == budget.read_log[0]["read_id"]
        physical.select.assert_awaited_once()


def test_bound_ordered_entities_are_isolated_from_the_model(db):
    ranking, _ = run(db, {"objective": "全市充电量前五街镇"}, action(
        metric="energy_kwh", intent="ranking", group_by=["district", "street"], top_n=5))
    assert len(ranking["rows"]) == 5
    ranking["rows"].reverse()
    decide = AsyncMock(return_value=action(metric="energy_kwh"))
    req = {"objective": "查昨天沿用原名单", "scope": {"date": "2026-09-06"},
           "references": [{"result_id": "rank1", "use": "ordered_entities"}],
           "resolved_refs": [{**ranking, "result_id": "rank1"}]}
    ev = asyncio.run(run_data(req, {"decide": decide, "ports": db}))[0]
    keys = lambda rows: [(row["district"], row["street"]) for row in rows]
    assert keys(ev["rows"]) == keys(ranking["rows"])
    assert ev["window"]["date"] == "2026-09-06"
    payload = decide.await_args.args[1]
    assert payload["ordered_entities"] == 5
    assert not {"resolved_refs", "rows", "sql", "messages"}.intersection(payload)
    db.calls.clear()
    blocked, calls = run(db, {**req, "resolved_refs": []}, action(metric="energy_kwh"))
    assert blocked["status"] == "insufficient" and not db.calls and not calls


def test_bounded_series_and_multi_metric_results(db):
    req = {"objective": "分时总负荷与车流量", "scope": {
        "district": "杨浦区", "date_range": ["2026-09-05", DAY], "slot_window": [69, 80],
    }}
    calls = [action(metric=m, intent="time", group_by=["date", "slot"])
             for m in ("charge_load_kw", "veh_count")]
    rows = asyncio.run(run_data(req, {"ports": db, "decide": AsyncMock(return_value={"calls": calls})}))
    assert len({ev["evidence_id"] for ev in rows}) == 2
    assert all(ev["status"] == "ok" and ev["coverage"]["expected_rows"] == 36 for ev in rows)
    assert all(len(ev["rows"]) == 36 and ev["scope"] == {"district": "杨浦区"} for ev in rows)


def test_generated_sql_preserves_interval_and_binds_values():
    sql = ("SELECT slot, SUM(veh_count) AS veh_count FROM dws_panel "
           "WHERE date BETWEEN '2026-09-05' AND '2026-09-07' AND slot BETWEEN 69 AND 80 GROUP BY slot")
    conditions = {"date_range": ["2026-09-05", DAY], "slot_window": [69, 80], "group_by": ["slot"]}
    query, params = bind_generated_sql(sql, conditions)
    assert DAY not in query and set(params.values()) == {"2026-09-05", DAY, 69, 80}
    for other in (sql.replace("69", "68"), sql.replace("2026-09-05", "2026-09-04"),
                  sql.replace(" AND slot BETWEEN 69 AND 80", "")):
        with pytest.raises(ValueError):
            bind_generated_sql(other, conditions)


QUESTION = "哪个建成年份的充电桩总额定功率最大？"
SQL = ("SELECT build_year, SUM(rated_power_kw) AS capacity_kw FROM dim_pile_info "
       "WHERE build_year > 0 GROUP BY build_year ORDER BY capacity_kw DESC LIMIT 1")


def test_only_sql_generation_gets_table_candidates_and_grouped_ranking_is_verified(db):
    plan = {**action("submit_read_query", metric="capacity_kw", group_by=["build_year"],
                     top_n=1, direction="DESC"),
            "checks": [{"id": "a", "kind": "grouped", "field": "build_year"},
                       {"id": "b", "kind": "ranking", "field": "capacity_kw"}]}
    req = {"objective": QUESTION,
           "requirements": [{"id": "a", "text": "按年汇总"}, {"id": "b", "text": "找出最大值"}]}
    decide = AsyncMock(side_effect=[plan, {"sql": SQL}])
    ev = asyncio.run(run_data(req, {"ports": db, "decide": decide}))[0]
    payload = decide.await_args_list[0].args[1]
    assert {"candidate_schema", "source", "sources"}.isdisjoint(payload)
    assert "lookup_hbase" not in decide.await_args_list[0].args[0]
    assert payload["available_tools"] == ["query_standard_metric", "submit_read_query"]
    sql_system, sql_context, purpose = decide.await_args_list[1].args
    assert purpose == "sql" and "dim_pile_info" in sql_context["candidate_tables"]
    assert "build_year" in sql_system
    assert "build_year" not in payload["standard_dimensions"]
    assert ev["semantic"]["group_by"] == ["build_year"]
    assert ev["semantic"]["aggregates"]["capacity_kw"]["operation"] == "SUM"
    assert ev["rows"] == [{"build_year": year, "capacity_kw": pytest.approx(9406.43, abs=.005)}
                          for year in (2016, 2017)]
    assert ev["coverage"]["tie_count"] == 2
    assert ev["data_status"] == "ok" and [r["state"] for r in ev["requirements"]] == ["met", "met"]


def test_sql_repair_with_shared_budget_and_auditable_ranking(db):
    budget = {"remaining": 2}
    ev, calls = run(db, {"objective": QUESTION}, action("submit_read_query"),
                    {"sql": SQL.replace("DESC", "ASC")}, {"sql": SQL}, sql_budget=budget)
    assert calls == ["data_plan", "sql", "sql_repair"]
    assert len(db.calls) == 1 and budget["remaining"] == 0
    assert ev["status"] == "ok" and ev["semantic"]["ranked_by"]["direction"] == "DESC"
    assert ev["rows"] == db._rows(SQL.replace("DESC LIMIT 1", "DESC, build_year ASC LIMIT 2"))
    assert ev["certified"] is False and ev["coverage"]["tie_count"] == 2
    assert ev["trace"]["attempt"] == 2 and ev["sql"]
    assert ev["unit"] == "kW" and ev["metric"] == "capacity_kw"


@pytest.mark.parametrize("sql", [
    "DELETE FROM dim_grid", "SELECT * FROM mysql.user", "SELECT unknown FROM dim_pile_info",
    "SELECT grid_id FROM dim_grid WHERE custom_handler(grid_id) = 1",
])
def test_denials_do_not_trigger_repair_or_a_second_draft(db, sql):
    budget = {"remaining": 2}
    ev, calls = run(db, {"objective": QUESTION}, action("submit_read_query"), {"sql": sql}, sql_budget=budget)
    assert not db.calls and calls == ["data_plan", "sql"]
    assert ev["status"] != "ok" and not ev["sql"] and not ev["rows"]
    other, calls = run(db, {"objective": QUESTION}, action("submit_read_query"), sql_budget=budget)
    assert not db.calls and calls == ["data_plan"] and other["status"] != "ok"
    assert budget["remaining"] == 1


def test_no_repair_on_empty_result_and_no_driver_error_disclosure(db):
    empty = SQL.replace("build_year > 0", "build_year > 3000")
    ev, calls = run(db, {"objective": QUESTION}, action("submit_read_query"), {"sql": empty})
    assert ev["status"] == "empty" and not ev["rows"]
    assert calls == ["data_plan", "sql"]


def test_metadata_and_statement_scope_follow_the_same_access_policy(db):
    permitted = frozenset(["dim_grid"])
    agent = AsyncMock(side_effect=[action("search_schema", query="充电桩建成年份"),
                                   action("submit_read_query"), {"sql": SQL}])
    cfg = {"ports": db, "decide": agent, "access": SimpleNamespace(tables=permitted)}
    ev = asyncio.run(run_data({"objective": QUESTION}, cfg))[0]
    assert ev["status"] != "ok" and not db.calls
    assert set(agent.await_args_list[1].args[1]["search_schema"]) <= permitted
    assert all("dim_pile_info" not in call.args[0] for call in agent.await_args_list)
    select = "WITH g AS (SELECT grid_id FROM dim_grid) SELECT grid_id FROM g"
    assert validate_sql_ast(select).tables == permitted


def test_agent_decision_and_tool_bounds(db):
    req = {"objective": "统计每日充电量"}
    info = action("get_metric_definition", metric="energy_kwh")
    ev, calls = run(db, req, info, info, info)
    assert calls == ["data_plan"] * 3 and ev["status"] != "ok" and not db.calls
    ev, calls = run(db, req, {"calls": [action(metric="energy_kwh")] * 6})
    assert calls == ["data_plan"] and ev["status"] != "ok" and not db.calls
    ev, calls = run(db, req, action("need_clarification", question="查看哪一天？"))
    assert ev["status"] == "need_clarification" and ev["question"] == "查看哪一天？"
    assert not db.calls


def test_coverage_is_computed_across_reads_and_never_asserted_by_the_model(db):
    req = {"objective": "当天电量与桩数", "scope": {"date": DAY}, "requirements": [
        {"id": "a", "text": "日电量"}, {"id": "b", "text": "桩数"},
    ]}
    energy = {**action(metric="energy_kwh"), "checks": [{"id": "a", "kind": "metric", "field": "energy_kwh"}]}
    count = {**action(metric="pile_count"), "checks": [{"id": "b", "kind": "metric", "field": "pile_count"}]}
    partial, _ = run(db, req, energy)
    assert partial["status"] == "ok" and partial["data_status"] == "partial"
    assert [x["state"] for x in partial["requirements"]] == ["met", "unmet"]
    assert "桩数" in partial["unmet"][0]
    false_claim, _ = run(db, req, {**energy, "checks": energy["checks"] + count["checks"]})
    assert false_claim["data_status"] == "partial" and "不一致" in false_claim["unmet"][0]
    records = asyncio.run(run_data(req, {"ports": db, "decide": AsyncMock(return_value={"calls": [energy, count]})}))
    assert len(records) == 2 and all(r["data_status"] == "ok" and not r["unmet"] for r in records)
    assert [x["evidence_ids"][0] for x in records[0]["requirements"]] == [r["evidence_id"] for r in records]
    db.calls.clear()
    for invalid in ({"id": "b", "state": "met"}, {"id": "unknown", "kind": "window"}):
        ev, _ = run(db, req, {**energy, "checks": [invalid]})
        assert ev["status"] != "ok" and not db.calls


def test_bound_list_holds_position_for_missing_day_and_reports_partial(db):
    ranking, _ = run(db, {"objective": "前五街镇"}, action(
        metric="energy_kwh", intent="ranking", group_by=["district", "street"], top_n=5))
    req = {"objective": "按原顺序查昨日各街镇充电量", "scope": {"date": "2026-09-06"},
           "references": [{"result_id": "r1", "use": "ordered_entities"}], "resolved_refs": [ranking],
           "requirements": [{"id": "a", "text": "名单及顺序不变"}, {"id": "b", "text": "各街镇充电量"}]}
    original = db.select

    async def missing(*args, **kwargs):
        result = await original(*args, **kwargs)
        result["rows"].pop(2)
        return result

    db.select = missing
    plan = {**action(metric="energy_kwh"), "checks": [
        {"id": "a", "kind": "ordered_entities"}, {"id": "b", "kind": "metric", "field": "energy_kwh"}]}
    ev, _ = run(db, req, plan)
    assert [r["street"] for r in ev["rows"]] == [r["street"] for r in ranking["rows"]]
    assert ev["rows"][2]["energy_kwh"] is None and ev["coverage"]["missing_positions"] == [3]
    assert [x["state"] for x in ev["requirements"]] == ["met", "partial"]
    assert ev["data_status"] == "partial" and ev["unmet"]


def test_shared_checks_extrema_and_omitted_checks_recovery(db):
    # 1. Multiple requirements sharing (kind, field) on a single district-compare query
    cmp_req = {
        "objective": "浦东新区和杨浦区的桩数对比",
        "scope": {"date": DAY},
        "requirements": [
            {"id": "pd_piles", "text": "浦东新区充电桩总数"},
            {"id": "yp_piles", "text": "杨浦区充电桩总数"},
        ],
    }
    cmp_plan = {
        **action(metric="pile_count", intent="compare", compare_districts=["浦东新区", "杨浦区"]),
        "checks": [
            {"id": "pd_piles", "kind": "metric", "field": "pile_count"},
            {"id": "yp_piles", "kind": "metric", "field": "pile_count"},
        ],
    }
    ev, _ = run(db, cmp_req, cmp_plan)
    assert ev["status"] == "ok" and ev["data_status"] == "ok" and not ev["unmet"]
    assert [r["state"] for r in ev["requirements"]] == ["met", "met"]

    # 2. Daily time series satisfies both grouped/series and ranking check for max day
    max_req = {
        "objective": "2026-09-01 至 2026-09-07 哪一天电量最高",
        "scope": {"date_range": ["2026-09-01", DAY]},
        "requirements": [
            {"id": "daily_energy", "text": "每日充电电量"},
            {"id": "max_day", "text": "电量最高的一天"},
        ],
    }
    max_plan = {
        **action(metric="energy_kwh", intent="time", group_by=["date"]),
        "checks": [
            {"id": "daily_energy", "kind": "grouped", "field": "date"},
            {"id": "max_day", "kind": "ranking", "field": "energy_kwh"},
        ],
    }
    ev, _ = run(db, max_req, max_plan)
    assert ev["status"] == "ok" and ev["data_status"] == "ok" and not ev["unmet"]
    assert [r["state"] for r in ev["requirements"]] == ["met", "met"]

    # 3. Omitted checks on a valid 7-day veh_count series recovers all 3 matching requirements
    veh_req = {
        "objective": "9月1日到9月7日全市车流量的最高与最低",
        "scope": {"date_range": ["2026-09-01", DAY]},
        "requirements": [
            {"id": "daily_veh", "text": "2026-09-01 至 2026-09-07 每日车流量"},
            {"id": "max_day", "text": "车流量最高的一天及数值"},
            {"id": "min_day", "text": "车流量最低的一天及数值"},
        ],
    }
    ev, _ = run(db, veh_req, action(metric="veh_count", intent="time", group_by=["date"]))
    assert ev["status"] == "ok" and ev["data_status"] == "ok" and not ev["unmet"]
    assert [r["state"] for r in ev["requirements"]] == ["met", "met", "met"]

    # 4. Omitted checks on a threshold-filtered grid count satisfies count, not unqueried detail list
    #    Also verifies comparison operator alias normalization ("gt" -> ">").
    flt_req = {
        "objective": "负载率超过1%的网格有几个",
        "scope": {"date": DAY},
        "requirements": [
            {"id": "count", "text": "负载率超过1%的网格数量"},
            {"id": "list", "text": "列出上述超阈值网格及其各自负载率清单"},
        ],
    }
    ev, _ = run(db, flt_req, action(metric="load_ratio", intent="filter", op="gt", threshold=0.01, count_of="grid_id"))
    assert ev["status"] == "ok" and ev["data_status"] == "partial"
    assert [r["state"] for r in ev["requirements"]] == ["met", "unmet"]

    # 5. Omitted checks NEVER satisfy a mismatched metric requirement
    wrong_req = {
        "objective": "查桩数",
        "scope": {"date": DAY},
        "requirements": [{"id": "piles", "text": "全市充电桩数"}],
    }
    before = len(db.calls)
    ev, _ = run(db, wrong_req, action(metric="energy_kwh"))
    assert ev["status"] == "insufficient" and len(db.calls) == before
    ev, _ = run(db, wrong_req, action(metric="pile_count"))
    assert ev["status"] == "ok" and [r["state"] for r in ev["requirements"]] == ["met"]


def test_wave3_range_threshold_count_slot_ranking_ratio_norm_hbase_guard_and_coverage(db):
    # 1. Interval threshold distinct grid count (1adb421) + percentage 1% -> 0.01 normalization (T06)
    rng_req = {
        "objective": "9月1日至9月7日全市负载率超过1%的网格有多少个",
        "scope": {"date_range": ["2026-09-01", DAY]},
    }
    inclusive = action(metric="load_ratio", intent="filter", op="≥", threshold=1, count_of="grid_id")
    ev, _ = run(db, rng_req, inclusive)
    assert ev["status"] == "insufficient" and not db.calls
    ev, _ = run(db, {**rng_req, "objective": rng_req["objective"].replace("超过", "大于等于")}, inclusive)
    assert ev["status"] == "ok" and ">=" in ev["sql"]
    ev, _ = run(db, rng_req, action(metric="load_ratio", intent="filter", op=">", threshold=1, count_of="grid_id"))
    assert ev["status"] == "ok" and "COUNT(DISTINCT" in (ev["sql"] or "")
    assert "区间内按每日阈值筛选并去重统计网格" in (ev.get("semantic") or {}).get("correction", "")

    # 2. Multi-day (date, slot) ranking stays ranking (does not blow up 500-row series check)
    slot_req = {
        "objective": "9月1日至9月7日充电负荷最高的3个时段",
        "scope": {"date_range": ["2026-09-01", DAY]},
    }
    ev_slot, _ = run(db, slot_req, action(metric="charge_load_kw", intent="ranking", group_by=["date", "slot"], top_n=3, direction="DESC"))
    assert ev_slot["status"] == "ok" and len(ev_slot["rows"]) == 3
    assert all("date" in r and "slot" in r for r in ev_slot["rows"])

    # 3. HBase lookup rejected cleanly when district-level ranking has no street/grid_id (B4)
    b4_req = {"objective": "浦东新区9月7日充电量前五的街镇", "scope": {"district": "浦东新区", "date": DAY}}
    ev_b4, _ = run(db, b4_req, {"tool": "lookup_hbase", "arguments": {"lookup_type": "street_daily", "district": "浦东新区", "top_n": 5}})
    assert ev_b4["status"] == "insufficient" and "query_standard_metric" in ev_b4["error"]

    # 4. Single-row receipt cannot satisfy two distinct shared requirements (coverage.py hardening)
    one_row_req = {
        "objective": "浦东新区和杨浦区的桩数对比",
        "scope": {"district": "浦东新区", "date": DAY},
        "requirements": [
            {"id": "pd_piles", "text": "浦东新区充电桩总数"},
            {"id": "yp_piles", "text": "杨浦区充电桩总数"},
        ],
    }
    ev_one, _ = run(db, one_row_req, {
        **action(metric="pile_count"),
        "checks": [
            {"id": "pd_piles", "kind": "metric", "field": "pile_count"},
            {"id": "yp_piles", "kind": "metric", "field": "pile_count"},
        ],
    })
    assert [r["state"] for r in ev_one["requirements"]] == ["unmet", "unmet"]

    # 5. Pure static dim_* SQL skips default date requirement (T02)
    from app.agents.query.sql import bind_generated_sql
    sql_out, _ = bind_generated_sql(
        "SELECT COUNT(*) AS grid_count FROM dim_grid_pile_profile LIMIT 1",
        {"data_date": DAY},
        "统计有桩网格数",
    )
    assert "dim_grid_pile_profile" in sql_out
