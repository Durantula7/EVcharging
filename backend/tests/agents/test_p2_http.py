"""Exercise the public HTTP contract with the unified Main Agent graph and isolated SQLite persistence."""

import asyncio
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
    body = dict(session_id=sid, message=text, **options)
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


@pytest.mark.parametrize("scenario", ["normal", "forecast_timeout", "no_forecast"])
def test_transport_equivalence_and_restart(restart, scenario):
    async def run():
        agent = restart(chat_sample_scenario=scenario)
        results = []
        async with client() as http:
            for i, stream in enumerate((False, True)):
                sid = f"session-{i}"
                first, meta = await ask(http, sid, FIRST, stream=stream)
                assert first["graph_version"] == "unified" and meta["mode"] == "mock"
                # Natural session memory: NO parent_turn_id / mode needed!
                second, meta = await ask(http, sid, SECOND, stream=stream)
                assert meta["status"] == ("ok" if scenario == "normal" else "partial")
                assert meta["mode"] == "mock"
                assert [o["output_id"] for o in second["outputs"]] == ["comparison", "risk"]
                assert second["table"] == second["outputs"][0]["table"]
                assert all(t["status"] not in ("pending", "running") for t in second["plan"])
                assert "window_evidence" not in second["snapshot"]
                results.append(
                    [
                        {k: o[k] for k in ("answer", "status", "table", "facts", "link", "window")}
                        for o in second["outputs"]
                    ]
                )
            assert results[0] == results[1]
            assert {c["port"] for c in agent.ports.calls} == {"realtime", "hive", "forecast", "hbase"}

            tid = second["turn_id"]
            for output_id, chart in (("comparison", "line"), ("risk", "table")):
                response = await http.patch(
                    f"{BASE}/turns/{tid}",
                    json={"view": {"selected_output_id": output_id, "outputs": {output_id: {"mark": chart}}}},
                )
                response.raise_for_status()
            await http.patch(f"{BASE}/turns/{tid}", json={"favorite": True})

        # Simulate backend restart: session memory + chat_evidence survive in SQLite!
        agent = restart()
        async with client() as http:
            saved = (await http.get(f"{BASE}/sessions/{sid}")).json()["data"]["session"]["turns"][-1]
            assert saved["favorite"] and saved["view"]["selected_output_id"] == "risk"
            assert set(saved["view"]["outputs"]) == {"risk", "comparison"}
            third, _ = await ask(http, sid, THIRD, stream=True)
            assert third["graph_version"] == "unified"
            assert third["outputs"][0]["facts"]["change_pct"] == 1.56
            assert third["outputs"][0]["facts"]["common_count"] == 34
            # Only 1 hive call for grid details; latest & history were reused from chat_evidence!
            assert [c["port"] for c in agent.ports.calls] == ["hive"]

            assert (await http.delete(f"{BASE}/sessions/{sid}")).status_code == 200
            # Session deleted -> no reusable evidence remains
            no_ev, _ = await ask(http, sid, THIRD)
            assert no_ev["status"] == "boundary" and len(agent.ports.calls) == 1

    asyncio.run(run())


def test_legacy_persisted_turns_readable_and_legacy_request_fields_ignored(restart):
    async def run():
        restart()
        store = get_chat_history_store()
        store.save_turn(
            session_id="legacy",
            turn_id="old",
            date="2026-09-07",
            question="全市桩数",
            result={"status": "answered", "intent": "aggregate", "mode": "explore", "answer": "旧回答"},
        )
        async with client() as http:
            # Legacy mode/parent_turn_id/parent_output_id fields are silently ignored without breaking
            res, _ = await ask(
                http,
                "legacy",
                "上海总共有多少根充电桩",
                parent_turn_id="old",
                parent_output_id="main",
                mode="strict",
            )
            assert res["graph_version"] == "unified" and res["table"]["row_count"] == 1
            turns = (await http.get(BASE + "/sessions/legacy")).json()["data"]["session"]["turns"]
            assert turns[0]["result"]["answer"] == "旧回答"
            assert len(turns) == 2

    asyncio.run(run())


def test_restarted_clarification_recovers_from_sqlite_pause(restart):
    async def run():
        restart()
        async with client() as http:
            q = "杨浦区的负荷是多少"
            initial, _ = await ask(http, "paused", q, context={"date": "2026-09-05"})
            assert initial["status"] == "clarify"
            tid = initial["turn_id"]
            reply = {"turn_id": tid, "choice_id": "avg_charge_load_kw"}

            # Simulate full server restart (in-memory checkpointer wiped, SQLite pause preserved)
            agent = restart()
            completed, _ = await ask(
                http,
                "paused",
                "日均充电负荷 (kW)",
                stream=True,
                resume=reply,
                context={"date": "2026-09-07"},
            )
            assert completed["status"] == "answered"
            assert completed["turn_id"] == tid
            assert "2026-09-05" in agent.ports.calls[0]["params"].values()
            assert "2026-09-05" in completed["answer"]
            assert len(get_chat_history_store().get_session("paused")["turns"]) == 1

    asyncio.run(run())
