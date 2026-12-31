"""Test the host, actual compiler and independent double reads, not model self-reports."""
from types import SimpleNamespace

import pytest

from app.agents.local_ports import SamplePorts
from app.agents.query.executor import reconciliation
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
