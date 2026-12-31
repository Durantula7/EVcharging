"""Threshold counts exercise the public turn path with real in-memory SQL and fixed decisions."""
import sqlite3

import pytest

from app.agents.conversation.delivery import explicit_outputs
from app.agents.lexicon import extract_slots
from app.agents.llm import LLMClient
from app.agents.local_ports import SamplePorts
from app.agents.orchestrator import AgentOrchestrator
from app.schemas.chat import ChatTurnRequest

PREFIX = "2026-09-07 全市负载率"
BOTH = PREFIX + "超过1%和不低于1%的网格各有几个？"


@pytest.fixture
def grids():
    p = SamplePorts()
    db = sqlite3.connect(":memory:", check_same_thread=False)
    p.db.backup(db)
    p.db.close()
    db.row_factory = sqlite3.Row
    db.execute("UPDATE ads_grid_heatmap SET load_ratio=NULL")
    for i, x in enumerate([0, .01, .02, .5, .8]):
        db.execute("""UPDATE ads_grid_heatmap SET load_ratio=? WHERE rowid=(
            SELECT rowid FROM ads_grid_heatmap WHERE date='2026-09-07' ORDER BY rowid LIMIT 1 OFFSET ?)""", (x,i))
    db.commit()
    db.execute("PRAGMA query_only=ON")
    p.db = db
    try:
        yield p
    finally:
        db.close()


async def ask(grids, question, *proposals):
    items = iter(proposals)
    current = None

    async def decide(system, payload, purpose):
        nonlocal current
        if purpose == "data_plan":
            return dict(calls=[dict(tool="query_standard_metric", arguments=dict(
                metric="load_ratio", intent="filter", count_of="grid_id", op=op, threshold=value))
                for op, value in current])
        current = next(items, None)
        if current:
            return dict(action="call", calls=[dict(tool="query_data", arguments=dict(
                objective=question + f"（本次{current[0][0]}{current[0][1]}）", scope=dict(date="2026-09-07")))])
        good = [o for o in payload["observations"] if o["status"] == "ok"]
        # A correct execution does not guarantee a complete model draft.
        return dict(action="answer", answer=good[-1]["answer"] if good else "无法完成",
                    refs=[o["result_id"] for o in good])

    agent = AgentOrchestrator(ports=grids, llm_client=LLMClient(enabled=False), decide=decide)
    return (await agent.handle_turn(ChatTurnRequest(contract_version=2, session_id="count", message=question))).data


@pytest.mark.anyio
@pytest.mark.parametrize("q", [BOTH, PREFIX + '超过1%的网格有几个”；再试“不低于1%”或“≥1%”'])
async def test_separate_boundaries_and_duplicate_synonym(grids, q):
    data = await ask(grids, q, [(">", .01), (">=", .01), ("≥", .01)])
    assert data.status == "answered" and not data.unmet, data.answer
    assert len(grids.calls) == len(data.outputs) == 2
    assert "超过 1% 的网格数为 3 个" in data.answer
    assert "不低于 1% 的网格数为 4 个" in data.answer


@pytest.mark.anyio
@pytest.mark.parametrize("first", [[], [(">", .2)]])
async def test_distinct_success_cannot_cover_missing_or_failed_count(grids, first):
    data = await ask(grids, BOTH, *([first] if first else []), [(">=", .01)])
    assert data.status == "partial" and "超过 1%" in " ".join(data.unmet)
    assert len(grids.calls) == 1 and len(data.outputs) == (2 if first else 1)


@pytest.mark.anyio
@pytest.mark.parametrize("text", ["超过1%但不高于50%", "不高于百分之五十且大于百分之一"])
async def test_interval_computes_one_intersection(grids, text):
    data = await ask(grids, PREFIX + text + "的网格有几个？", [(">", .01)])
    assert data.status == "answered" and len(grids.calls) == 1, data.answer
    assert "1%" in data.answer and "50%" in data.answer and "2 个" in data.answer


@pytest.mark.anyio
async def test_crossed_comparison_never_passes(grids):
    data = await ask(grids, PREFIX + "超过1%但不高于50%的网格有几个？", [("<=", .01)])
    assert data.status != "answered" and not grids.calls


def test_rewording_does_not_drop_total_or_pair_across_clauses():
    assert {g.op for g in explicit_outputs("9月1日至7日车流量总共多少，最高和最低时段是哪些？")} == {
        "sum", "argmax", "argmin"}
    assert extract_slots("负载率超过1%但不高于50%").threshold is None
    goals = explicit_outputs(PREFIX + "大于1%且小于2%的网格数量有多少？")
    assert len(goals) == 1 and len(goals[0].predicates) == 2
    assert len(explicit_outputs("有多少个网格的负载率超过1%且低于2%？")[0].predicates) == 2


@pytest.mark.anyio
@pytest.mark.parametrize("follow", ["改成不低于1%呢？", "改成不低于1%的网格有几个？", "刚才临界值没算，这回改成不低于的。"])
async def test_edit_keeps_measured_quantity_not_count_column(grids, follow):
    async def decide(system, payload, purpose):
        first = payload["question"].startswith(PREFIX)
        if purpose == "data_plan":
            return dict(tool="query_standard_metric", arguments=dict(
                metric="load_ratio" if first else "grid_count", intent="filter",
                count_of="grid_id", op=">" if first else ">=", threshold=.01))
        if payload["observations"]:
            card = payload["observations"][-1]
            return dict(action="answer", answer=card["answer"], refs=[card["result_id"]])
        return dict(action="call", calls=[dict(tool="query_data", arguments=dict(objective=payload["question"]))])

    agent = AgentOrchestrator(ports=grids, llm_client=LLMClient(enabled=False), decide=decide)
    for q, n in [(PREFIX + "超过1%的网格有几个？", 3), (follow, 4)]:
        data = (await agent.handle_turn(ChatTurnRequest(contract_version=2, session_id="change", message=q))).data
        assert data.status == "answered" and f"{n} 个" in data.answer and "负载率" in data.answer


@pytest.mark.anyio
async def test_two_named_counts_and_unresolved_union(grids):
    data = await ask(grids, PREFIX + "超过1%的网格有几个？" + PREFIX + "不低于2%的网格有几个？",
                     [(">", .01), (">=", .02)])
    assert data.status == "answered" and len(data.outputs) == 2, data.answer
    assert "超过 1%" in data.answer and "不低于 2%" in data.answer
    grids.calls.clear()
    data = await ask(grids, PREFIX + "低于1%或高于50%的网格有几个？", [("<", .01)])
    assert data.status != "answered" and not grids.calls


@pytest.mark.anyio
@pytest.mark.parametrize("text", ["超过1%的网格有几个，低于2%的有几个？", "超过1%和低于2%的网格各多少个？"])
async def test_two_questions_with_opposite_directions_are_not_an_interval(grids, text):
    data = await ask(grids, PREFIX + text, [(">", .01), ("<", .02)])
    assert data.status == "answered" and len(data.outputs) == 2, data.answer
    assert "超过 1% 的网格数为 3 个" in data.answer
    assert "低于 2% 的网格数为 2 个" in data.answer


@pytest.mark.anyio
async def test_explicit_percent_has_the_same_units_in_single_and_multi_counts(grids):
    data = await ask(grids, BOTH, [(">", 1), (">=", 1)])
    assert data.status == "answered" and len(data.outputs) == 2, data.answer
    assert "超过 1% 的网格数为 3 个" in data.answer
    assert "不低于 1% 的网格数为 4 个" in data.answer


@pytest.mark.anyio
async def test_percent_conversion_does_not_weaken_bound_check(grids):
    data = await ask(grids, PREFIX + "超过1%且不高于50%的网格有几个？", [("<=", 50)])
    assert data.status == "answered" and "2 个" in data.answer
    grids.calls.clear()
    for question, proposed in [("超过0.01", 1), ("超过1%", .02)]:
        data = await ask(grids, PREFIX + question + "的网格有几个？", [(">", proposed)])
        assert data.status != "answered" and not grids.calls
