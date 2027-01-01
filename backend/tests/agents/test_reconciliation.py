"""Test the host, actual compiler and independent double reads, not model self-reports."""
from types import SimpleNamespace

import pytest

from app.agents.local_ports import SamplePorts
from app.agents.query.executor import reconciliation
from app.agents.query.reconcile import reconciliation_report
from app.agents.runtime.execution import Budget
from .test_goal_integrity import ask, proposal, scripted

QUESTION = "用 MySQL 和 Hive 对账，9月7日全市18点的充电负荷是否一致？"
PLAN = dict(tool="query_standard_metric", arguments=dict(metric="charge_load_kw", date="2026-09-07", slot=73))


@pytest.fixture
def ports(monkeypatch):
    monkeypatch.setattr(Budget, "coverage", SimpleNamespace(
        status=lambda *a, **kw: "verified", batch=lambda *a: "same",
    ))
    db = SamplePorts()
    yield db
    db.db.close()


@pytest.mark.anyio
@pytest.mark.parametrize("fails", [False, True])
async def test_compare_compiles_one_logical_plan_and_never_uses_one_db_twice(ports, fails):
    if fails:
        ports.scenario = "hive_timeout"
    queries = [proposal("query_data", f"用 {engine} 核对负荷", source=dict(required=engine),
                        scope=dict(date="2026-09-07", slot=73)) for engine in ("mysql", "hive")]
    result = await ask(scripted(ports, *queries, plan=PLAN), QUESTION)
    assert [c["port"] for c in ports.calls] == ["mysql", "hive"], result.answer
    assert ports.calls[0]["params"] == ports.calls[1]["params"]
    assert ports.calls[0]["sql"] == ports.calls[1]["sql"]
    assert len(result.outputs) == result.usage.reads == 2
    assert len({e.evidence_id for card in result.outputs for e in card.evidence}) == 2
    assert result.status == "partial" and not result.clarify  # neither mock nor failure can prove equality
    assert "无法判定" in result.answer or "无法完成" in result.answer


@pytest.mark.anyio
async def test_synthetic_driver_receipts_include_two_read_ids_and_engine_budgets(ports, monkeypatch):
    # Inject the driver contract, including provenance. This only tests wiring.
    select = ports.select

    async def driver(engine, *args, **kwargs):
        result = await select(engine, *args, **kwargs)
        return dict(result, engine=engine, source=f"{engine}.cpw_app.dws_panel", mode="real")

    monkeypatch.setattr(ports, "mode", "real")
    monkeypatch.setattr(ports, "select", driver)
    agent = scripted(ports, proposal("query_data", QUESTION), plan=PLAN)
    result = await ask(agent, QUESTION)
    assert [c["port"] for c in ports.calls] == ["mysql", "hive"], result.answer
    mysql, hive = (c["timeout_s"] for c in ports.calls)
    assert 0 < mysql <= 10 and 10 < hive <= 30
    assert "记录一致" in result.answer and result.status == "answered", result.answer
    assert result.reconciliation is not None
    assert result.reconciliation["status"] == "equal"
    assert result.reconciliation["items"][0]["proof"]["type"] == "batch"


@pytest.mark.anyio
@pytest.mark.parametrize("constraint", ["禁止使用 Hive，", "仅允许使用 MySQL，"])
async def test_excluding_a_required_engine_never_reads_the_other_one(ports, constraint):
    agent = scripted(ports, proposal("query_data", QUESTION), plan=PLAN)
    result = await ask(agent, constraint + QUESTION)
    assert not ports.calls and result.status != "answered"


@pytest.mark.parametrize("mismatch", ["null", "row", "key", "batch", "unknown", "truncated", "cache", "length", None])
def test_compare_checks_keys_nulls_and_raw_precision(mismatch):
    snapshot = SimpleNamespace(
        status=lambda *a, **kw: "unknown" if mismatch == "unknown" else "verified",
        batch=lambda engine, table: engine if mismatch == "batch" else "snapshot",
    )
    def ev(engine, rows):
        return dict(engine=engine, expected_source=engine, status="ok", certified=True, mode="real",
                    trace=dict(read_id="shared" if mismatch == "cache" else engine),
                    coverage={}, semantic=dict(tables=["dws_panel"]), window={}, rows=rows)
    left = ev("mysql", [dict(slot=2, kw=None), dict(slot=1, kw=1.001)])
    right = ev("hive", [dict(slot=1, kw=1.001), dict(slot=2, kw=None)])
    if mismatch == "null":
        right["rows"][1]["kw"] = 0
    if mismatch == "row":
        right["rows"][0]["kw"] = 1.002
    if mismatch == "key":
        right["rows"][0]["slot"] = 3
    if mismatch == "truncated":
        right["truncated"] = True
    if mismatch == "length":
        right["rows"].pop()
    text, complete = reconciliation([left, right], snapshot)
    assert complete == (mismatch not in {"batch", "unknown", "truncated", "cache"})
    assert ("记录一致" in text) == (mismatch is None)


def _evidence(engine, rows, *, pair_id="pair-1", scope=None, window=None, tables=None):
    return dict(
        engine=engine, expected_source=engine, status="ok", certified=True, mode="real",
        trace=dict(read_id=f"read-{engine}"), pair_id=pair_id, coverage={}, scope=scope or {},
        window=window or {}, rows=rows, semantic=dict(tables=tables or ["dws_panel"]),
        unit="kW", metric="charge_load_kw", actual_source=f"{engine} test",
    )


class _Coverage:
    def __init__(self, *, snapshot=("sha256:same", "sha256:same"), batches=None, state="verified"):
        self.snapshots = dict(zip(("mysql", "hive"), snapshot))
        self.batches = batches or {}
        self.state = state

    def status(self, engine, table, **keys):
        return self.state

    def batch(self, engine, table):
        return self.batches.get((engine, table))

    def snapshot_id(self, engine):
        return self.snapshots.get(engine)


def test_snapshot_provenance_makes_dws_panel_comparable():
    coverage = _Coverage(
        batches={("mysql", "dws_panel"): "mysql-etl", ("hive", "dws_panel"): "hive-build"},
    )
    left_rows = [
        dict(date="2026-09-07", slot=73, district="杨浦区", charge_load_kw=4777.0),
        dict(date="2026-09-07", slot=74, district="杨浦区", charge_load_kw=4800.5),
    ]
    right_rows = list(reversed(left_rows))
    report = reconciliation_report([
        _evidence("mysql", left_rows, scope={"district": "杨浦区"},
                  window={"date": "2026-09-07"}, tables=["dws_panel"]),
        _evidence("hive", right_rows, scope={"district": "杨浦区"},
                  window={"date": "2026-09-07"}, tables=["dws_panel"]),
    ], coverage)
    assert report["status"] == "equal" and report["comparable"]
    item = report["items"][0]
    assert item["id"] == "pair-1"
    assert item["proof"]["type"] == "snapshot" and item["proof"]["snapshot_id"] == "sha256:same"
    assert item["summary"]["rows_left"] == item["summary"]["rows_right"] == 2
    assert item["summary"]["matched_keys"] == 2 and not item["differences"]
    assert "记录一致" in report["message"]


def test_rounding_and_real_value_difference_are_distinguished():
    rows = [dict(date="2026-09-07", slot=1, charge_load_kw=100.0000001)]
    near = _Coverage()
    report = reconciliation_report([
        _evidence("mysql", rows), _evidence("hive", [dict(rows[0], charge_load_kw=100.0000002)]),
    ], near)
    assert report["status"] == "equal_with_rounding" and report["comparable"]
    assert report["items"][0]["summary"]["precision_differences"] == 1
    assert report["items"][0]["differences"][0]["kind"] == "rounding"

    report = reconciliation_report([
        _evidence("mysql", rows), _evidence("hive", [dict(rows[0], charge_load_kw=101.0)]),
    ], near)
    assert report["status"] == "different" and report["comparable"]
    assert report["items"][0]["differences"][0]["field"] == "charge_load_kw"
    assert report["items"][0]["differences"][0]["kind"] == "value"
    assert "记录一致" not in report["message"]


def test_missing_and_extra_keys_are_reported():
    left = [dict(date="2026-09-07", slot=1, kw=1.0), dict(date="2026-09-07", slot=2, kw=2.0)]
    right = [dict(date="2026-09-07", slot=1, kw=1.0), dict(date="2026-09-07", slot=3, kw=2.0)]
    report = reconciliation_report([_evidence("mysql", left), _evidence("hive", right)], _Coverage())
    item = report["items"][0]
    assert report["status"] == "different"
    assert item["summary"]["missing_in_right"] == 1 and item["summary"]["extra_in_right"] == 1
    assert {diff["kind"] for diff in item["differences"]} == {"missing_in_right", "extra_in_right"}


def test_different_snapshot_is_observed_only_not_equal():
    coverage = _Coverage(snapshot=("sha256:mysql", "sha256:hive"),
                         batches={("mysql", "dws_panel"): "m", ("hive", "dws_panel"): "h"})
    report = reconciliation_report([
        _evidence("mysql", [dict(slot=1, kw=1.0)]),
        _evidence("hive", [dict(slot=1, kw=1.0)]),
    ], coverage)
    assert report["status"] == "observed_only" and not report["comparable"]
    assert "仅列两库观察值" in report["message"] and not report["items"][0]["differences"]


@pytest.mark.anyio
async def test_multi_stat_reconciliation_runs_each_pair_and_attaches_report(ports, monkeypatch):
    select = ports.select

    async def driver(engine, *args, **kwargs):
        result = await select(engine, *args, **kwargs)
        return dict(result, engine=engine, source=f"{engine}.cpw_app.dws_panel", mode="real")

    monkeypatch.setattr(ports, "mode", "real")
    monkeypatch.setattr(ports, "select", driver)
    question = "用 MySQL 和 Hive 对账，9月7日全市充电负荷最高和最低时段是否一致？"
    plan = dict(tool="query_standard_metric",
                arguments=dict(metric="charge_load_kw", stats=["argmax", "argmin"], date="2026-09-07"))
    result = await ask(scripted(ports, proposal("query_data", question), plan=plan), question)
    assert result.status == "answered", result.answer
    # One shared window-summary SQL per engine serves both argmax and argmin.
    assert [call["port"] for call in ports.calls] == ["mysql", "hive"]
    assert result.usage.reads == 2
    assert result.reconciliation is not None
    assert result.reconciliation["status"] == "equal"
    assert result.reconciliation["summary"]["items"] == 2
    assert all(item["proof"]["type"] == "batch" for item in result.reconciliation["items"])
    assert "记录一致" in result.answer

# --- expanded reconciliation: custom SQL, >3 items, business actions ---
from app.agents.llm import LLMClient
from app.agents.orchestrator import AgentOrchestrator
from app.schemas.chat import ChatTurnRequest
import uuid


def _real_select(ports):
    select = ports.select

    async def driver(engine, *args, **kwargs):
        result = await select(engine, *args, **kwargs)
        return dict(result, engine=engine, source=f"{engine}.cpw_app", mode="real")
    return driver


async def _run_turn(agent, question):
    req = ChatTurnRequest(contract_version=2, session_id="recon-" + uuid.uuid4().hex, message=question)
    return (await agent.handle_turn(req)).data


@pytest.mark.anyio
async def test_custom_sql_reconciliation_generates_once_and_executes_both_engines(ports, monkeypatch):
    monkeypatch.setattr(ports, "mode", "real")
    monkeypatch.setattr(ports, "select", _real_select(ports))
    sql_calls = []
    sql = "SELECT COALESCE(SUM(charge_load_kw), 0) AS kw FROM dws_panel WHERE `date` = '2026-09-07' AND slot = 73"
    question = "用 MySQL 和 Hive 对账，9月7日18点全市充电负荷是多少？"

    async def decide(system, payload, purpose):
        if purpose == "data_plan":
            return {"tool": "submit_read_query", "arguments": {}}
        if purpose == "sql":
            sql_calls.append(payload)
            return {"sql": sql}
        obs = payload.get("observations") or []
        if not obs:
            return {"action": "call", "calls": [{"tool": "query_data", "arguments": {"objective": question}}]}
        return {"action": "answer", "answer": "见对账。",
                "refs": [c["result_id"] for c in obs if c["status"] in ("ok", "partial")]}

    agent = AgentOrchestrator(ports=ports, decide=decide, llm_client=LLMClient(enabled=False))
    result = await _run_turn(agent, question)
    assert result.status == "answered", result.answer
    assert [c["port"] for c in ports.calls] == ["mysql", "hive"]
    assert len(sql_calls) == 1 and sql_calls[0].get("engines") == ["mysql", "hive"]
    assert ports.calls[0]["sql"] == ports.calls[1]["sql"]
    report = result.reconciliation
    assert report and report["status"] == "equal" and report["comparable"]
    assert report["items"][0]["kind"] == "custom_sql"
    assert report["items"][0]["proof"]["type"] == "batch"
    assert "同一逻辑 SQL" in report["message"]


def test_transpile_sql_translates_dialect_and_keeps_named_placeholders():
    from app.agents.query.sql import transpile_sql
    mysql = ("SELECT IFNULL(SUM(charge_load_kw), 0) AS kw, "
             "DATE_FORMAT(`date`, '%Y-%m-%d') AS day FROM dws_panel "
             "WHERE `date` = :v1 AND slot = :v2 GROUP BY DATE_FORMAT(`date`, '%Y-%m-%d')")
    hive = transpile_sql(mysql, "hive")
    assert "COALESCE" in hive and "yyyy-MM-dd" in hive
    assert ":v1" in hive and ":v2" in hive
    assert transpile_sql(hive, "mysql")  # dialect is parseable by sqlglot"

@pytest.mark.anyio
async def test_more_than_three_reconciled_items_run_within_read_budget(ports, monkeypatch):
    monkeypatch.setattr(ports, "mode", "real")
    monkeypatch.setattr(ports, "select", _real_select(ports))
    question = "用 MySQL 和 Hive 对账，9月7日全市充电负荷和车流量各自最高最低时段是否一致？"
    plan = {"calls": [
        {"tool": "query_standard_metric", "arguments": {"metric": "charge_load_kw",
         "stats": ["argmax", "argmin"], "date": "2026-09-07"}},
        {"tool": "query_standard_metric", "arguments": {"metric": "veh_count",
         "stats": ["argmax", "argmin"], "date": "2026-09-07"}},
    ]}
    result = await ask(scripted(ports, proposal("query_data", question), plan=plan), question)
    assert result.status == "answered", result.answer
    # Two metrics x two engines; argmax/argmin within each metric share a read.
    assert result.usage.reads == 4 and len(ports.calls) == 4
    assert [c["port"] for c in ports.calls] == ["mysql", "hive"] * 2
    report = result.reconciliation
    assert report and report["status"] == "equal"
    assert report["summary"]["items"] == 4 and report["summary"]["counts"] == {"equal": 4}


@pytest.mark.anyio
async def test_business_supply_gap_reconciles_reads_and_derived_result(ports, monkeypatch):
    monkeypatch.setattr(ports, "mode", "real")
    monkeypatch.setattr(ports, "select", _real_select(ports))
    question = "用 MySQL 和 Hive 对账，9月7日杨浦区供需缺口前三个网格是否一致？"
    call = proposal("analyze_supply_gap", "供需缺口前三个网格", scope={"district": "杨浦区", "date": "2026-09-07"}, top_n=3)

    async def decide(system, payload, purpose):
        obs = payload.get("observations") or []
        if not obs:
            return {"action": "call", "calls": [call]}
        return {"action": "answer", "answer": "见核对。",
                "refs": [c["result_id"] for c in obs if c["status"] in ("ok", "partial")]}

    agent = AgentOrchestrator(ports=ports, decide=decide, llm_client=LLMClient(enabled=False))
    result = await _run_turn(agent, question)
    assert result.status == "answered", result.answer
    assert [c["port"] for c in ports.calls] == ["mysql", "hive"]
    report = result.reconciliation
    assert report and report["status"] == "equal" and report["comparable"]
    kinds = [item["kind"] for item in report["items"]]
    assert "business_result" in kinds and "standard" in kinds
    assert report["summary"]["items"] == 2
    assert "记录一致" in result.answer


@pytest.mark.anyio
async def test_realtime_comparison_reconciles_channel_and_offline_window(ports, monkeypatch):
    monkeypatch.setattr(ports, "mode", "real")
    monkeypatch.setattr(ports, "select", _real_select(ports))
    realtime_read = ports.realtime_read

    async def rt(kind, filters=None):
        result = await realtime_read(kind, filters)
        return dict(result, mode="real", source=result.get("source") or "cpw_app.rt_grid_15min")

    monkeypatch.setattr(ports, "realtime_read", rt)
    question = "用 MySQL 和 Hive 对账，长海路街道最新完整窗口的负荷与离线同期比较是否一致？"
    call = proposal("compare_realtime_load", "最新窗口与同期比较",
                    scope={"district": "杨浦区", "street": "长海路街道"}, sample_policy="daily")

    async def decide(system, payload, purpose):
        obs = payload.get("observations") or []
        if not obs:
            return {"action": "call", "calls": [call]}
        return {"action": "answer", "answer": "见核对。",
                "refs": [c["result_id"] for c in obs if c["status"] in ("ok", "partial")]}

    agent = AgentOrchestrator(ports=ports, decide=decide, llm_client=LLMClient(enabled=False))
    result = await _run_turn(agent, question)
    assert result.status == "answered", result.answer
    assert [c["port"] for c in ports.calls] == ["realtime", "mysql", "hive", "mysql", "hive"]
    report = result.reconciliation
    assert report and report["status"] == "equal" and report["comparable"]
    kinds = [item["kind"] for item in report["items"]]
    assert "realtime_channel" in kinds and "business_result" in kinds
    assert report["scope_note"] and "实时" in report["scope_note"]
    assert "实时值取自 MySQL 实时服务" in result.answer


@pytest.mark.anyio
async def test_forecast_reconciliation_covers_actual_baseline_and_notes_prediction(ports, monkeypatch):
    monkeypatch.setattr(ports, "mode", "real")
    monkeypatch.setattr(ports, "select", _real_select(ports))
    forecast_read = ports.forecast_read

    async def fc(kind, filters=None):
        result = await forecast_read(kind, filters)
        return dict(result, mode="real")

    monkeypatch.setattr(ports, "forecast_read", fc)
    question = "用 MySQL 和 Hive 对账，9月7日长海路街道19:30的预测与实际负荷是否一致？"
    call = proposal("analyze_forecast_risk", "预测对比",
                    scope={"district": "杨浦区", "street": "长海路街道", "date": "2026-09-07", "slot": 79},
                    method="series")

    async def decide(system, payload, purpose):
        obs = payload.get("observations") or []
        if not obs:
            return {"action": "call", "calls": [call]}
        return {"action": "answer", "answer": "见核对。",
                "refs": [c["result_id"] for c in obs if c["status"] in ("ok", "partial")]}

    agent = AgentOrchestrator(ports=ports, decide=decide, llm_client=LLMClient(enabled=False))
    result = await _run_turn(agent, question)
    assert result.status == "answered", result.answer
    assert [c["port"] for c in ports.calls] == ["forecast", "mysql", "hive"]
    report = result.reconciliation
    assert report and report["status"] == "equal" and report["comparable"]
    kinds = [item["kind"] for item in report["items"]]
    assert "forecast_channel" in kinds and "standard" in kinds
    assert "预测值仅存于 MySQL 预测服务" in report["scope_note"]
    assert "预测值仅存于 MySQL 预测服务" in result.answer


def test_hive_binding_translation_converts_date_format_parameters():
    from app.agents.query.sql import translate_hive_bindings
    sql = ("SELECT DATE_FORMAT(`date`, :v3) AS day, SUM(charge_load_kw) AS kw FROM dws_panel "
           "WHERE `date` = :v1 AND slot = :v2 GROUP BY DATE_FORMAT(`date`, :v4)")
    bindings = {"v1": "2026-09-07", "v2": 73, "v3": "%Y-%m-%d", "v4": "%Y-%m-%d"}
    translated = translate_hive_bindings(sql, bindings)
    assert translated["v3"] == translated["v4"] == "yyyy-MM-dd"
    assert translated["v1"] == "2026-09-07" and translated["v2"] == 73
    with pytest.raises(ValueError):
        translate_hive_bindings(sql, {**bindings, "v3": "%Q"})


@pytest.mark.anyio
async def test_bare_reconciliation_request_runs_both_engines_and_attaches_report(ports, monkeypatch):
    monkeypatch.setattr(ports, "mode", "real")
    monkeypatch.setattr(ports, "select", _real_select(ports))
    question = "对账9月1日到9月4日全市车流量总和、最高与最低时段"
    plan = {"tool": "query_standard_metric", "arguments": {
        "metric": "veh_count", "stats": ["sum", "argmax", "argmin"],
        "date_range": ["2026-09-01", "2026-09-04"], "group_by": ["date", "slot"],
    }}
    result = await ask(scripted(ports, proposal("query_data", question), plan=plan), question)
    assert result.status == "answered", result.answer
    # One window-summary read per engine serves sum + argmax + argmin.
    assert [c["port"] for c in ports.calls] == ["mysql", "hive"]
    assert result.usage.reads == 2
    assert len(result.outputs) == 6
    report = result.reconciliation
    assert report is not None and report["status"] == "equal" and report["comparable"] is True
    assert report["summary"]["items"] == 3
    assert all(item["status"] == "equal" for item in report["items"])
    assert "mysql" in result.answer and "hive" in result.answer


@pytest.mark.anyio
async def test_bare_reconciliation_with_hive_timeout_keeps_incomplete_report(ports, monkeypatch):
    monkeypatch.setattr(ports, "mode", "real")
    monkeypatch.setattr(ports, "select", _real_select(ports))
    ports.scenario = "hive_timeout"
    question = "对账9月1日到9月4日全市车流量总和、最高与最低时段"
    plan = {"tool": "query_standard_metric", "arguments": {
        "metric": "veh_count", "stats": ["sum", "argmax", "argmin"],
        "date_range": ["2026-09-01", "2026-09-04"], "group_by": ["date", "slot"],
    }}
    result = await ask(scripted(ports, proposal("query_data", question), plan=plan), question)
    # One MySQL read plus one failed Hive attempt; later stats reuse both results.
    assert [c["port"] for c in ports.calls] == ["mysql", "hive"]
    report = result.reconciliation
    assert report is not None
    assert report["status"] == "incomplete" and report["comparable"] is False
    assert report["summary"]["items"] == 3
    assert all(item["status"] == "incomplete" for item in report["items"])
    assert result.status == "partial", result.answer
    assert any("未完成" in line or "无法" in line for line in [result.answer])


def test_bare_reconciliation_intent_needs_no_source_names_but_loose_verify_does():
    from app.agents.conversation.binding import TurnBounds
    from app.agents.semantic.dimensions import get_default_street_cache

    cache = get_default_street_cache()
    assert TurnBounds("对账9月1日到9月4日全市车流量总和、最高与最低时段", cache).pair is True
    assert TurnBounds("用 MySQL 和 Hive 核对9月1日全市充电负荷", cache).pair is True
    assert TurnBounds("核对一下9月1日全市充电负荷", cache).pair is False
    assert TurnBounds("不要对账，只统计9月1日全市车流量", cache).pair is False
    # Colloquial / variant spellings used by operators still mean dual-engine reconciliation.
    assert TurnBounds("双库对撞2026-09-07 全市负载率超过1%的网格有几个", cache).pair is True
    assert TurnBounds("对帐2026-09-07 全市负载率超过1%的网格有几个", cache).pair is True
    assert TurnBounds("双库对比9月7日全市充电负荷", cache).pair is True
    assert TurnBounds("不要双库对撞，只统计9月7日全市负载率", cache).pair is False


@pytest.mark.anyio
async def test_dual_engine_colloquial_reconciliation_runs_mysql_and_hive(ports, monkeypatch):
    monkeypatch.setattr(ports, "mode", "real")
    monkeypatch.setattr(ports, "select", _real_select(ports))
    for question in (
        "双库对撞2026-09-07 全市负载率超过1%的网格有几个",
        "对帐2026-09-07 全市负载率超过1%的网格有几个",
    ):
        ports.calls.clear()
        plan = {"tool": "query_standard_metric", "arguments": {
            "metric": "load_ratio", "intent": "filter", "op": ">", "threshold": 0.01,
            "count_of": "grid_id", "date": "2026-09-07",
        }}
        result = await ask(scripted(ports, proposal("query_data", question), plan=plan), question)
        assert [c["port"] for c in ports.calls] == ["mysql", "hive"], result.answer
        assert result.usage.reads == 2
        assert result.reconciliation_requested is True
        assert result.reconciliation is not None
        assert result.reconciliation["status"] == "equal"
        assert result.reconciliation["summary"]["items"] == 1
        assert result.status == "answered", result.answer
        # Both reads are visible as separate route/observe steps in the thought chain.
        titles = [p.title for p in result.progress]
        assert any("MySQL" in title for title in titles)
        assert any("Hive" in title for title in titles)
