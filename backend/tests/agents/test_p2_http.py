"""Exercise the public HTTP contract with real LangGraph instances and isolated history."""
import asyncio
import json

import httpx
import pytest

from app.agents.orchestrator import AgentOrchestrator
from app.agents.settings import AgentSettings
from app.agents.storage import get_chat_history_store
from app.main import create_app

FIRST = "看长海路街道 9 月 7 日全天负荷"
SECOND = "这里最新的负荷比前五天同期怎样？下个时段有风险吗？"
THIRD = "只比较六天都有记录的网格呢？"
BOTH = "长海路街道最新完整窗口比过去五天同一时段变化多少？下个时段有过载风险吗？"
BASE = "/api/v1/chat"


@pytest.fixture
def restart(monkeypatch, tmp_path):
    monkeypatch.setenv("CHAT_HISTORY_DB_PATH", str(tmp_path / "http-test.db"))

    def switch(**options):
        settings = AgentSettings(llm_enabled=False, chat_sample_ports="all", app_env="test",
                                 _env_file=None, **options)
        agent = AgentOrchestrator(settings=settings)
        agent.ports.sample.delays.clear()
        monkeypatch.setattr("app.api.v1.chat.get_default_orchestrator", lambda: agent)
        return agent
    return switch


def client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://test")


async def ask(http, sid, text, *, stream=False, parent=None, selected=None, **options):
    body = dict(session_id=sid, message=text, parent_turn_id=parent, parent_output_id=selected, **options)
    response = await http.post(BASE + "/turn", json=body, headers={
        "Accept": "application/x-ndjson" if stream else "application/json"})
    response.raise_for_status()
    if stream:
        assert response.headers["content-type"].startswith("application/x-ndjson")
        events = list(map(json.loads, response.text.splitlines()))
        assert [e["type"] for e in events if e["type"] in ("error", "final")] == ["final"]
        envelope = events[-1]
        assert events[0]["mode"] == envelope["data"]["mode"]
        partials = [e["output"] for e in events if e.get("output")]
        for output in partials:
            assert output in envelope["data"]["outputs"]
    else:
        envelope = response.json()
    data = envelope["data"]
    assert data["elapsed_ms"] >= 0
    record = get_chat_history_store().get_turn(sid, data["turn_id"])
    assert record["result"] == data
    return data, envelope["meta"]


@pytest.mark.parametrize("scenario", ["normal", "forecast_timeout", "no_forecast"])
def test_transport_equivalence_and_restart(restart, scenario):
    async def run():
        agent = restart(chat_sample_scenario=scenario)
        results = []
        async with client() as http:
            for i, stream in enumerate((False, True)):
                sid = f"session-{i}"
                first, meta = await ask(http, sid, FIRST, stream=stream, mode="explore")
                assert first["mode"] == "auto" and meta["mode"] == "mock"
                second, meta = await ask(http, sid, SECOND, stream=stream, parent=first["turn_id"],
                                         selected="main", mode="strict")
                assert meta["status"] == ("ok" if scenario == "normal" else "partial")
                assert meta["mode"] == "mock" and second["mode"] == "strict"
                assert [o["output_id"] for o in second["outputs"]] == ["comparison", "risk"]
                assert second["table"] == second["outputs"][0]["table"]
                assert all(t["status"] not in ("pending", "running") for t in second["plan"])
                results.append([{k: o[k] for k in ("answer", "status", "table", "facts", "link", "window")}
                                for o in second["outputs"]])
            assert results[0] == results[1]
            assert {c["port"] for c in agent.ports.calls} == {"realtime", "hive", "forecast", "hbase"}
            tid = second["turn_id"]
            for output_id, chart in (("comparison", "line"), ("risk", "table")):
                response = await http.patch(f"{BASE}/turns/{tid}", json={"view": {
                    "selected_output_id": output_id, "outputs": {output_id: {"mark": chart}}}})
                response.raise_for_status()
            await http.patch(f"{BASE}/turns/{tid}", json={"favorite": True})

        agent = restart(chat_graph_version="v1")
        async with client() as http:
            saved = (await http.get(f"{BASE}/sessions/{sid}")).json()["data"]["session"]["turns"][-1]
            assert saved["favorite"] and saved["view"]["selected_output_id"] == "risk"
            assert set(saved["view"]["outputs"]) == {"risk", "comparison"}
            third, _ = await ask(http, sid, THIRD, parent=tid, selected="comparison", stream=True, mode="strict")
            assert third["graph_version"] == "v2"
            assert third["outputs"][0]["facts"]["change_pct"] == 1.56
            assert [c["port"] for c in agent.ports.calls] == ["hive"]
            assert (await http.delete(f"{BASE}/sessions/{sid}")).status_code == 200
            expired, _ = await ask(http, sid, THIRD, parent=third["turn_id"], selected="comparison")
            assert expired["status"] == "boundary" and len(agent.ports.calls) == 1
    asyncio.run(run())


def test_legacy_json_and_rollout_switches(restart):
    async def run():
        restart(chat_graph_version="v2")
        store = get_chat_history_store()
        store.save_turn(session_id="legacy", turn_id="old", date="2026-09-07", question="全市桩数",
                        result={"status": "answered", "intent": "aggregate", "mode": "explore", "answer": "旧回答"})
        async with client() as http:
            old, _ = await ask(http, "legacy", "上海总共有多少根充电桩", parent="old")
            assert old["graph_version"] == "v1" and old["table"]["row_count"] == 1
            v2, _ = await ask(http, "modern", BOTH)
            assert v2["graph_version"] == "v2" and len(v2["outputs"]) == 2
            restart(chat_graph_version="v1")
            legacy, _ = await ask(http, "rollback", "哪个建成年份的充电桩总额定功率最大", mode="strict")
            assert legacy["graph_version"] == "v1" and legacy["status"] == "boundary"
            original = (await http.get(BASE + "/sessions/modern")).json()["data"]["session"]["turns"][0]
            assert original["result"] == v2
            agent = restart(chat_rollout="single")
            denied, _ = await ask(http, "modern", BOTH, parent=v2["turn_id"])
            assert denied["status"] == "boundary" and not agent.ports.calls
            single, _ = await ask(http, "limited", FIRST)
            assert single["table"]["row_count"] == 96
            agent = restart(chat_rollout="multi")
            no_details, _ = await ask(http, "modern", THIRD, parent=v2["turn_id"], selected="comparison")
            assert no_details["outputs"][0]["status"] == "insufficient"
            assert "未开放" in no_details["answer"] and not agent.ports.calls
            restart()
            original = (await http.get(BASE + "/sessions/legacy")).json()["data"]["session"]["turns"][0]
            assert original["result"]["answer"] == "旧回答"
            pinned, _ = await ask(http, "rollback", FIRST)
            assert pinned["graph_version"] == "v1"
    asyncio.run(run())


def test_restarted_clarification_requires_new_consent_to_original_conditions(restart):
    async def run():
        restart()
        async with client() as http:
            q = "杨浦区的负荷是多少"
            initial, _ = await ask(http, "paused", q, mode="strict", context={"date": "2026-09-05"})
            assert initial["status"] == "clarify"
            tid = initial["turn_id"]
            reply = {"turn_id": tid, "choice_id": "avg_charge_load_kw"}
            agent = restart(chat_default_mode="auto")
            restored, _ = await ask(http, "paused", "日均", stream=True, resume=reply, context={"date": "2026-09-07"})
            assert restored["mode"] == "strict" and restored["status"] == "clarify"
            assert restored["turn_id"] == tid and not agent.ports.calls
            assert restored["clarify"]["options"] == initial["clarify"]["options"]
            assert restored["snapshot"]["context"]["date"] == "2026-09-05"
            assert restored["snapshot"]["question"] == q
            assert get_chat_history_store().get_turn("paused", tid)["date"] == "2026-09-05"
            completed, _ = await ask(http, "paused", "日均", resume=reply)
            assert completed["status"] == "answered" and completed["mode"] == "strict"
            assert "2026-09-05" in agent.ports.calls[0]["params"].values()
            assert "2026-09-05" in completed["answer"] and len(agent.ports.calls) == 1
            assert len(get_chat_history_store().get_session("paused")["turns"]) == 1
    asyncio.run(run())
