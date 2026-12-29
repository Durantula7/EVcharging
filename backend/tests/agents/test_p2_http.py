"""Exercise the public HTTP contract with the dual Agent runtime and isolated SQLite persistence."""

import json

import httpx
import pytest

from app.agents.orchestrator import AgentOrchestrator
from app.agents.settings import AgentSettings
from app.agents.storage import get_chat_history_store, reset_chat_history_store
from app.main import create_app

FIRST = "看长海路街道 9 月 7 日全天负荷"
SECOND = "这里最新的负荷比前五天同期怎样？下个时段有风险吗？"
THIRD = "只比较六天都有记录的网格呢？"
BOTH = "长海路街道最新完整窗口比过去五天同一时段变化多少？下个时段有过载风险吗？"
BASE = "/api/v1/chat"


@pytest.fixture
def restart(monkeypatch, tmp_path):
    monkeypatch.setenv("CHAT_HISTORY_DB_PATH", str(tmp_path / "http-test.db"))
    reset_chat_history_store()

    def switch(**options):
        reset_chat_history_store()
        settings = AgentSettings(
            llm_enabled=False,
            chat_sample_ports="all",
            app_env="test",
            _env_file=None,
            **options,
        )
        agent = AgentOrchestrator(settings=settings)
        agent.ports.sample.delays.clear()
        monkeypatch.setattr("app.api.v1.chat.get_default_orchestrator", lambda: agent)
        return agent

    yield switch
    reset_chat_history_store()


def client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://test")


async def ask(http, sid, text, *, stream=False, **options):
    body = dict(contract_version=2, session_id=sid, message=text, **options)
    response = await http.post(
        BASE + "/turn",
        json=body,
        headers={"Accept": "application/x-ndjson" if stream else "application/json"},
    )
    response.raise_for_status()
    if stream:
        assert response.headers["content-type"].startswith("application/x-ndjson")
        events = list(map(json.loads, response.text.splitlines()))
        assert [e["type"] for e in events if e["type"] in ("error", "final")] == ["final"]
        envelope = events[-1]
        partials = [e["output"] for e in events if e.get("output")]
        for output in partials:
            assert output in envelope["data"]["outputs"]
    else:
        envelope = response.json()
    data = envelope["data"]
    assert data["elapsed_ms"] >= 0
    record = get_chat_history_store().get_turn(sid, data["turn_id"])
    assert record is not None and record["result"] == data
    return data, envelope["meta"]



@pytest.mark.anyio
@pytest.mark.parametrize("stream",[True, False])
async def test_verified_result_round_trip(restart,stream):
    agent = restart()
    async with client() as http:
        result, meta = await ask(http, "count", "上海市总共有多少根充电桩", stream=stream)
        assert result["status"] == "answered" and meta["mode"] == "mock"
        card, = result["outputs"]
        assert card["table"]["rows"] == [{"pile_count":250}] and "250 根" in result["answer"]
        assert card["sql"] and "dim_pile_info" in card["sql"]
        assert result["usage"]["reads"] == len(agent.ports.calls) == 1
        assert card["result_id"] == result["primary_result_id"]
        assert result["contract_version"] == 2
        assert not ({"graph_version","plan","mode","steps","snapshot"} & result.keys())


@pytest.mark.anyio
@pytest.mark.parametrize("old",[{"mode":"strict"},{"mode":"auto"},{"mode":"explore"},{"parent_output_id":"x"},
                                {"graph_version":"v2"},{"permissions":["mysql"]},{"contract_version":1},
                                {"context":{"mode":"strict"}},{"parent_turn_id":"x"}])
async def test_p04_reject_before_execution(restart,old):
    agent = restart()
    async with client() as http:
        body = {"session_id":"x", "message":"全市桩数", "contract_version":2, **old}
        for fmt in ("application/json","application/x-ndjson"):
            r = await http.post(BASE+"/turn", json=body, headers={"Accept":fmt})
            assert r.status_code == 422
    assert not agent.ports.calls
    assert not get_chat_history_store().list_sessions()


@pytest.mark.anyio
async def test_archived_history_is_view_only(restart):
    agent = restart()
    store = get_chat_history_store()
    store.save_turn("legacy","old","全市桩数","",dict(status="answered",mode="strict",answer="旧回答"))
    async with client() as http:
        summary = (await http.get(BASE+"/sessions")).json()["data"]["sessions"][0]
        assert summary["archived"]
        session = (await http.get(BASE+"/sessions/legacy")).json()["data"]["session"]
        assert session["archived"] and session["turns"][0]["result"]["answer"] == "旧回答"
        assert "mode" not in session["turns"][0]["result"]
        r = await http.post(BASE+"/turn", json=dict(contract_version=2, session_id="legacy",message="全市桩数"))
        assert r.status_code == 409 and not agent.ports.calls
        p = await http.patch(BASE+"/turns/old", json=dict(favorite=True))
        assert p.status_code == 409 and p.json()["error"]["code"] == "SESSION_ARCHIVED"
        missing = await http.patch(BASE+"/turns/does-not-exist", json=dict(favorite=True))
        assert missing.status_code == 404
        d = await http.delete(BASE+"/sessions/legacy")
        assert d.status_code == 200 and d.json()["data"]["deleted"] is True
        assert (await http.get(BASE+"/sessions")).json()["data"]["sessions"] == []
