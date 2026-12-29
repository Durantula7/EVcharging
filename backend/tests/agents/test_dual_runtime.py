"""Phase 1 contracts, independent of any planning model."""
import asyncio
import time

import pytest
from pydantic import ValidationError

from app.agents.local_ports import SamplePorts
from app.agents.runtime.execution import Access, AuthorizedPorts, Budget, DataRequest, SourceConstraint
from app.agents.settings import AgentSettings
from app.schemas.chat import ChatTurnRequest, ModelUsage


@pytest.mark.parametrize("field", ["mode", "graph_version", "parent_task_id", "sql", "acl", "tools"])
def test_untrusted_fields_are_rejected(field):
    with pytest.raises(ValidationError):
        ChatTurnRequest.model_validate(dict(contract_version=2, session_id="demo", message="桩数", **{field:"strict"}))
    with pytest.raises(ValidationError):
        DataRequest.model_validate(dict(objective="桩数", **{field:"strict"}))


def budget(**limits):
    return Budget(Access("demo", "turn"), AgentSettings(**limits), ModelUsage().model_dump(), time.monotonic()+30)


def test_model_budget_reserves_last_decision():
    b = budget(chat_max_model_calls=3)
    assert b.reserve_model(True)
    assert b.reserve_model(False)
    assert not b.reserve_model(False)
    assert b.reserve_model(True)
    assert not b.reserve_model(True)


@pytest.mark.anyio
async def test_shared_read_budget_authorizes_even_on_cache_hit():
    raw = SamplePorts()
    b = budget(chat_max_reads=1)
    ports = AuthorizedPorts(raw, b, SourceConstraint(), "c1")
    sql = "SELECT COUNT(*) AS pile_count FROM dim_pile_info"
    result = await ports.select("mysql", sql)
    assert result["rows"] == [{"pile_count":250}]
    result["rows"].clear()
    assert (await ports.select("mysql", sql))["rows"]
    restricted = AuthorizedPorts(raw, b, SourceConstraint(exclude=["mysql"]), "c2")
    with pytest.raises(PermissionError):
        await restricted.select("mysql", sql)
    with pytest.raises(PermissionError):
        await ports.select("hive", sql)
    with pytest.raises(PermissionError):
        await ports.select("mysql", "SELECT * FROM outside_catalog")
    b.cancelled = True
    with pytest.raises(asyncio.CancelledError):
        await ports.select("mysql", sql)
    assert len(raw.calls) == b.usage["reads"] == 1


@pytest.mark.anyio
@pytest.mark.parametrize("fail", [False,True])
async def test_concurrent_repeated_reads_are_charged_once_per_turn(fail):
    raw = SamplePorts("forecast_timeout" if fail else "normal", delays={"forecast":.01})
    b = budget()
    ports = [AuthorizedPorts(raw,b,SourceConstraint(),str(i)) for i in range(3)]
    async def read(p):
        return await p.forecast_read("heatmap",{"slot":80,"street":"长海路街道","district":"杨浦区"})
    results = await asyncio.gather(*map(read,ports[:2]), return_exceptions=True)
    results.extend(await asyncio.gather(read(ports[-1]),return_exceptions=True))
    assert all(isinstance(r,Exception)==fail for r in results)
    assert len(raw.calls)==b.usage["reads"]==1
    again = AuthorizedPorts(raw,budget(),SourceConstraint(),"next")
    await asyncio.gather(read(again),return_exceptions=True)
    assert len(raw.calls)==2


@pytest.mark.anyio
async def test_authorized_ports_hive_timeout_cap_and_timeout_independent_dedup():
    raw = SamplePorts()
    b = budget(hive_query_timeout_sec=30)
    ports = AuthorizedPorts(raw, b, SourceConstraint(), "c-hive")
    sql = "SELECT COUNT(*) AS pile_count FROM dim_pile_info"
    r1 = await ports.select("hive", sql, timeout_s=30)
    r2 = await ports.select("hive", sql, timeout_s=22)
    assert r1["rows"] == r2["rows"] == [{"pile_count": 250}]
    assert len(raw.calls) == 1 and raw.calls[0]["timeout_s"] == 30
    # Failure memoization also hits across shrinking timeout_s values
    raw_to = SamplePorts("hive_timeout")
    b_to = budget(hive_query_timeout_sec=30)
    ports_to = AuthorizedPorts(raw_to, b_to, SourceConstraint(), "c-to")
    with pytest.raises(Exception):
        await ports_to.select("hive", sql, timeout_s=30)
    with pytest.raises(Exception):
        await ports_to.select("hive", sql, timeout_s=18)
    assert len(raw_to.calls) == 1
