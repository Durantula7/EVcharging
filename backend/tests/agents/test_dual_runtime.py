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
async def test_read_cache_never_crosses_a_narrower_action_grant():
    raw, b = SamplePorts(), budget()
    try:
        sql = "SELECT COUNT(*) AS pile_count FROM dim_pile_info"
        first = AuthorizedPorts(raw, b, SourceConstraint(), "c1")
        second = AuthorizedPorts(raw, b, SourceConstraint(required="mysql"), "c2")
        assert (await first.select("mysql", sql))["read_id"] != (await second.select("mysql", sql))["read_id"]
        assert b.usage["reads"] == 2
    finally:
        raw.db.close()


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
    assert len(raw.calls) == b.usage["reads"] == len(b.read_log) == 1
    assert b.read_log[0]["cache_hits"] == 1 and b.read_log[0]["status"] == "ok"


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
    assert len(raw.calls) == 1 and 10 < raw.calls[0]["timeout_s"] <= 30
    # MySQL keeps its 10-second hard bound regardless of the Hive setting.
    mysql_raw = SamplePorts()
    mysql_ports = AuthorizedPorts(mysql_raw, budget(hive_query_timeout_sec=30), SourceConstraint(), "c-mysql")
    await mysql_ports.select("mysql", "SELECT COUNT(*) AS pile_count FROM dim_pile_info", timeout_s=30)
    assert len(mysql_raw.calls) == 1 and 0 < mysql_raw.calls[0]["timeout_s"] <= 10
    # Failure memoization also hits across shrinking timeout_s values
    raw_to = SamplePorts("hive_timeout")
    b_to = budget(hive_query_timeout_sec=30)
    ports_to = AuthorizedPorts(raw_to, b_to, SourceConstraint(), "c-to")
    with pytest.raises(Exception):
        await ports_to.select("hive", sql, timeout_s=30)
    with pytest.raises(Exception):
        await ports_to.select("hive", sql, timeout_s=18)
    assert len(raw_to.calls) == 1


SQL = "SELECT COUNT(*) AS pile_count FROM dim_pile_info"


@pytest.mark.anyio
@pytest.mark.parametrize("engine", ["mysql", "hive"])
@pytest.mark.parametrize("queue", ["turn", "driver"])
async def test_expiring_in_queue_never_charges_an_unstarted_read(monkeypatch, engine, queue):
    from app.agents.hive.mysql_ro import AgentPorts

    b = budget(hive_enabled=True, chat_max_concurrency=1)
    raw = AgentPorts(b.settings)
    ports = AuthorizedPorts(raw, b, SourceConstraint(), "queued")
    monkeypatch.setattr(raw, "_execute_ro_sync", lambda *a, **kw: pytest.fail("MySQL started"))
    monkeypatch.setattr("app.agents.hive.mysql_ro.read_hive", lambda *a: pytest.fail("Hive started"))
    sem = b.semaphore if queue == "turn" else raw._get_semaphore()
    async with sem, asyncio.timeout(1):
        with pytest.raises(TimeoutError):
            await ports.select(engine, SQL, timeout_s=.04)
    assert b.usage["reads"] == ports.attempts == 0


@pytest.mark.anyio
@pytest.mark.parametrize("engine", ["mysql", "hive"])
async def test_cancelled_while_queued_for_worker_cannot_start_late(monkeypatch, engine):
    from app.agents.hive.mysql_ro import AgentPorts

    b = budget(hive_enabled=True)
    raw = AgentPorts(b.settings)
    ports = AuthorizedPorts(raw, b, SourceConstraint(), "queued")
    pending = asyncio.get_running_loop().create_future()

    async def hold_worker(run):
        pending.set_result(run)
        await asyncio.Event().wait()

    monkeypatch.setattr(asyncio, "to_thread", hold_worker)
    monkeypatch.setattr(raw, "_execute_ro_sync", lambda *a, **kw: pytest.fail("MySQL started"))
    monkeypatch.setattr("app.agents.hive.mysql_ro.read_hive", lambda *a: pytest.fail("Hive started"))
    async with asyncio.timeout(1):
        task = asyncio.create_task(ports.select(engine, SQL))
        late_start = await pending
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(TimeoutError):
            late_start()
    assert b.usage["reads"] == ports.attempts == 0


@pytest.mark.anyio
@pytest.mark.parametrize("engine", ["mysql", "hive"])
async def test_outer_timeout_memoizes_a_started_read_including_different_task_ids(engine):
    started = asyncio.Event()

    class Slow:
        async def select(self, *args, timeout_s, **kwargs):
            assert 0 < timeout_s <= .4
            started.set()
            await asyncio.sleep(2)

    b = budget()
    b.deadline = time.monotonic() + .4
    first, second = (AuthorizedPorts(Slow(), b, SourceConstraint(), k) for k in ("a", "b"))
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(.08):
            await first.select(engine, SQL, timeout_s=30)
    assert started.is_set()
    with pytest.raises(TimeoutError):
        await second.select(engine, SQL, timeout_s=1)
    assert b.usage["reads"] == first.attempts == 1 and second.attempts == 0
    assert len(b.read_log) == 1 and b.read_log[0]["status"] == "failed"


@pytest.mark.anyio
async def test_joiner_timeout_neither_charges_nor_cancels_the_owner():
    gate = asyncio.Event()
    waiting = asyncio.Event()

    class Paused:
        async def select(self, *args, **kwargs):
            waiting.set()
            await gate.wait()
            return {"rows": [{"pile_count": 250}]}

    b = budget()
    first, second = (AuthorizedPorts(Paused(), b, SourceConstraint(), k) for k in ("a", "b"))
    owner = asyncio.create_task(first.select("mysql", SQL))
    async with asyncio.timeout(1):
        await waiting.wait()
        with pytest.raises(TimeoutError):
            await second.select("mysql", SQL, timeout_s=.03)
        gate.set()
        original = await owner
        assert await second.select("mysql", SQL) == original
    assert b.usage["reads"] == first.attempts == 1 and second.attempts == 0
