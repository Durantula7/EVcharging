"""Cross the two model boundaries, SQL executor and v2 reporting together."""
import pytest

from app.agents.local_ports import SamplePorts
from .test_goal_integrity import ask, proposal, scripted


@pytest.fixture
def ports():
    db = SamplePorts()
    yield db
    db.db.close()


async def run(ports, text, partition, dimensions, top_n, **scope):
    args = dict(intent="ranking", metric="energy_kwh", direction="DESC", top_n=top_n,
                group_by=dimensions, partition_by=[partition], **scope)
    agent = scripted(ports, proposal("query_data", text, scope=scope),
                     plan=dict(tool="query_standard_metric", arguments=args),
                     answer="这是全市统一榜单，第一名是某地。")
    result = await ask(agent, text)
    assert len(result.outputs) == 1, result.answer
    card, = result.outputs
    assert len(ports.calls) == 1, result.answer
    assert card.semantic.query_spec["partition_by"] == [partition]
    assert card.chart_type == "table" and card.chart_spec.mark == "table"
    assert card.facts["primary_metric"] == "energy_kwh"
    assert not card.table.truncated
    assert [col.key for col in card.table.columns][:2] == [partition, "group_rank"]
    assert card.table.columns[1].role == "dimension"
    assert card.answer in result.answer and "全市统一榜单" not in result.answer
    for location in (card.link, card.map_spec):
        assert location.scope == "city" and location.metric == "energy_kwh"
        assert not (location.grid_id or location.street or location.focus)
    return result, card


@pytest.mark.anyio
async def test_seven_daily_rankings_keep_all_rows_and_identifiers(ports):
    days = ["2026-09-01", "2026-09-07"]
    result, card = await run(ports, "9月1日至7日每天充电量前三的街道", "date",
                             ["date", "district", "street"], 3, date_range=days)
    assert result.status == "answered", result.unmet
    assert len(card.table.rows) == 21
    assert card.map_spec.date_range == days
    for day in range(1, 8):
        date = f"2026-09-0{day}"
        actual = [r for r in card.table.rows if r["date"] == date]
        expected = ports.db.execute(
            "SELECT district,street,energy_kwh FROM ads_street_daily WHERE date=? "
            "AND energy_kwh IS NOT NULL ORDER BY energy_kwh DESC,district,street LIMIT 3", (date,),
        ).fetchall()
        assert [r["group_rank"] for r in actual] == [1, 2, 3]
        assert [(r["district"], r["street"], r["energy_kwh"]) for r in actual] == list(map(tuple, expected))
        line = next(s for s in result.answer.splitlines() if s.startswith(date))
        assert all(r["district"] + r["street"] in line for r in actual)


@pytest.mark.anyio
@pytest.mark.parametrize("question", ["9月1日至7日每天充电量最高的前21个街镇", "每天每区充电量前三的网格"])
async def test_permanent_group_limits_do_not_consume_repair_attempts(ports, question):
    agent = scripted(ports, proposal("query_data", question))
    result = await ask(agent, question)
    assert result.status == "boundary"
    assert not ports.calls and result.usage.reads == 0
    assert "每组" in result.answer or "同时" in result.answer


@pytest.mark.anyio
async def test_short_districts_are_visible_and_cannot_pass_as_one_global_list(ports):
    result, card = await run(ports, "9月7日各区充电量最高的两个网格", "district",
                             ["district", "grid_id"], 2, date="2026-09-07")
    assert result.status == card.status == "partial"
    assert len(card.facts["group_counts"]) == 16
    assert 0 in card.facts["short_groups"].values()
    assert 1 in card.facts["short_groups"].values()
    assert card.facts["short_groups"] == card.evidence[0].coverage["short_groups"]
    assert all(d in result.answer for d in card.facts["short_groups"])
    assert "不足" in result.answer
