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
    assert [call["port"] for call in ports.calls] == ["mysql", "hive", "mysql", "hive"]
    assert result.usage.reads == 4
    assert result.reconciliation is not None
    assert result.reconciliation["status"] == "equal"
    assert result.reconciliation["summary"]["items"] == 2
    assert all(item["proof"]["type"] == "batch" for item in result.reconciliation["items"])
    assert "记录一致" in result.answer
