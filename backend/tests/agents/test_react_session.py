"""Session ownership, durable clarification and data references on the P2 pipeline."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.agents.graph.memory import make_thread_id
from app.agents.graph.nodes.clarify import clarification_query_message, fallback_clarification_message
from app.agents.local_ports import SamplePorts
from app.agents.orchestrator import AgentOrchestrator, ChatTurnError, ChatTurnRequest
from app.agents.settings import AgentSettings
from app.agents.storage import get_chat_history_store, reset_chat_history_store
from app.main import create_app

BASE = "/api/v1/chat"
STREAM = {"Accept": "application/x-ndjson"}


@pytest.fixture
def agent(monkeypatch):
    instance = AgentOrchestrator(
        ports=SamplePorts(delays={}),
        settings=AgentSettings(llm_enabled=False, _env_file=None),
    )
    monkeypatch.setattr("app.api.v1.chat.get_default_orchestrator", lambda: instance)
    return instance


def client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://test")


def test_ten_session_conflicts_before_headers_and_independent_progress(agent):
    async def run():
        arrived = asyncio.Event()
        release = asyncio.Event()
        select = agent.ports.select
        waiting = 0

        async def hold_first_queries(*args, **kwargs):
            nonlocal waiting
            waiting += 1
            if waiting == 10:
                arrived.set()
            await release.wait()
            return await select(*args, **kwargs)

        agent.ports.select = hold_first_queries
        async with client() as http:
            requests = {
                f"parallel-{i}": "上海市有多少根充电桩" if i % 2 else "杨浦区的充电桩有多少根"
                for i in range(10)
            }
            first = [
                asyncio.create_task(http.post(
                    BASE + "/turn", json={"session_id": sid, "message": text}, headers=STREAM,
                )) for sid, text in requests.items()
            ]
            try:
                await asyncio.wait_for(arrived.wait(), 5)
                for i, sid in enumerate(requests):
                    second = await http.post(
                        BASE + "/turn", json={"session_id": sid, "message": "9 月 7 日全市电量"},
                        headers=STREAM if i % 2 else {},
                    )
                    deleted = await http.delete(BASE + "/sessions/" + sid)
                    assert second.status_code == deleted.status_code == 409
                    assert second.json()["error"]["code"] == "SESSION_BUSY"
            finally:
                release.set()
                responses = await asyncio.gather(*first)
            assert len(agent.ports.calls) == 10
            for i, (sid, response) in enumerate(zip(requests, responses, strict=True)):
                assert response.status_code == 200
                events = [json.loads(line) for line in response.text.splitlines()]
                start, final = events[0], events[-1]
                assert start["session_id"] == final["data"]["session_id"] == sid
                assert start["turn_id"] == final["data"]["turn_id"]
                assert start["request_id"] == final["meta"]["request_id"]
                expected = {"pile_count": 250} if i % 2 else {"district": "杨浦区", "pile_count": 199}
                assert final["data"]["table"]["rows"] == [expected]
                assert len(get_chat_history_store().get_session(sid)["turns"]) == 1
                assert (await http.delete(BASE + "/sessions/" + sid)).status_code == 200
        assert not agent.checkpointer.storage

    asyncio.run(run())


def test_cancelled_pause_cannot_be_restored_or_cancel_new_pause(agent):
    async def run():
        body = {"session_id": "paused", "message": "杨浦区的负荷是多少"}
        async with client() as http:
            first = (await http.post(BASE + "/turn", json=body)).json()["data"]
            tid = first["turn_id"]
            assert first["status"] == "clarify"
            stored = (await http.get(BASE + "/sessions/paused")).json()["data"]["session"]
            assert stored["pause_turn_id"] == tid
            url = f"{BASE}/turns/{tid}"
            cancel = {"session_id": "paused", "cancel_pause": True}
            response = await http.patch(url, json=cancel)
            assert response.status_code == 200
            assert response.json()["data"]["turn"]["result"]["clarify"] is None
            abandoned = await http.post(BASE + "/turn", json={
                **body, "resume": {"turn_id": tid, "choice_id": "avg_charge_load_kw"},
            }, headers=STREAM)
            assert abandoned.status_code == 409
            assert abandoned.json()["error"]["code"] == "PAUSE_EXPIRED"
            assert not agent.ports.calls
            next_tid = (await http.post(BASE + "/turn", json=body)).json()["data"]["turn_id"]
            assert (await http.patch(url, json=cancel)).status_code == 409
            assert agent.memory_manager.load("paused")["pause"]["turn_id"] == next_tid != tid

    asyncio.run(run())


def test_resume_from_sqlite_retains_goal_and_mode_after_restart(agent):
    async def run():
        sid = "resume"
        question = "9 月 6 日，哪条街道的负载率最高？"
        clarify = {
            "action": "clarify", "clarify": {"slot": "district", "question": "限定哪个区？"},
        }
        reply = {"action": "direct", "direct_reply": "可以，先解释比较方法。"}
        model = AsyncMock(side_effect=[clarify, reply])
        with patch("app.agents.graph.nodes.understand.generate_json", model):
            for instance in [agent, restarted := AgentOrchestrator(ports=agent.ports, settings=agent.settings)]:
                instance.llm_client.enabled = True
                instance.llm_client.api_key = "test-key"
            first = (await agent.handle_turn(ChatTurnRequest(
                session_id=sid, message=question, mode="strict",
            ))).data
            assert first.status == "clarify" and first.mode == "strict"
            assert not agent.checkpointer.storage
            text = "不用查了，先解释比较方法"
            resumed = (await restarted.handle_turn(ChatTurnRequest(
                session_id=sid, message=text, resume={"turn_id": first.turn_id, "text": text},
            ))).data
            assert resumed.turn_id == first.turn_id
            assert resumed.mode == "strict" and resumed.status == "answered"
            assert question in model.await_args.args[1] and text in model.await_args.args[1]
            assert not agent.ports.calls and not restarted.memory_manager.load(sid)["pause"]
            assert len(get_chat_history_store().get_session(sid)["turns"]) == 1

    asyncio.run(run())


def test_mismatched_snapshot_never_published_or_saved(agent):
    async def run():
        with patch.object(agent.graph, "aget_state", return_value=SimpleNamespace(values={
            "session_id": "other", "turn_id": "stale", "request_id": "different",
            "data": {"session_id": "other", "turn_id": "stale", "answer": "wrong"},
        })):
            events = [ev async for ev in agent.stream_turn(ChatTurnRequest(session_id="mine", message="你好"))]
        assert events[-1]["type"] == "error"
        assert "wrong" not in str(events)
        assert get_chat_history_store().get_session("mine") is None
        assert not agent.checkpointer.storage

    asyncio.run(run())


def test_clarification_replay_keeps_both_answers_and_original_conditions():
    question = "9月6日该区的充电负荷是多少"
    state = {"message": question, "clarification": {
        "original_message": question, "slot": "metric", "text": "日均充电负荷",
        "previous": {"original_message": question, "slot": "district", "text": "杨浦区"},
    }}
    assert clarification_query_message(state) == question + "（补充：杨浦区）（补充：日均充电负荷）"
    assert fallback_clarification_message(state) == "9月6日杨浦区的日均充电负荷是多少"


@pytest.mark.parametrize("day", [6, 7])
def test_model_cannot_change_original_date_after_district_clarification(agent, day):
    async def run():
        agent.llm_client.enabled = True
        agent.llm_client.api_key = "test-key"
        question = "9月6日充电量最高的五个街道"
        clarify = {"action": "clarify", "clarify": {"slot": "district", "question": "限定哪个区？"}}
        execute = {"action": "execute", "tasks": [{
            "task_id": "ranking", "role": "query", "question": f"9月{day}日杨浦区充电量最高的五个街道",
            "query_spec": {"intent": "ranking", "metric": "energy_kwh", "district": "杨浦区",
                           "group_by": ["district", "street"], "top_n": 5, "date": f"2026-09-0{day}"},
        }]}
        model = AsyncMock(side_effect=[clarify, execute, {"action": "direct", "direct_reply": ""}])
        with patch("app.agents.graph.nodes.understand.generate_json", model):
            first = (await agent.handle_turn(ChatTurnRequest(session_id="date", message=question))).data
            assert first.status == "clarify"
            result = (await agent.handle_turn(ChatTurnRequest(
                session_id="date", message="杨浦区", resume={"turn_id": first.turn_id, "text": "杨浦区"},
            ))).data
        assert result.turn_id == first.turn_id
        memory = agent.memory_manager.load("date")
        assert memory["messages"][-1]["user"] == question + "（补充：杨浦区）"
        if day == 6:
            assert len(agent.ports.calls) == 1 and result.outputs[0].status == "ok"
            assert memory["active_state"]["data_date"] == "2026-09-06"
            assert memory["active_state"]["district"] == "杨浦区"
        else:
            assert not agent.ports.calls
            assert "不一致" in result.answer
            assert not memory["active_state"]

    asyncio.run(run())


def test_scope_followup_uses_immediate_previous_turn_not_stale_topic(agent):
    async def run():
        sid = "scope-latest"
        await agent.handle_turn(ChatTurnRequest(session_id=sid, message="杨浦区负载率超过1%的网格有几个"))
        await agent.handle_turn(ChatTurnRequest(session_id=sid, message="那浦东新区呢"))
        await agent.handle_turn(ChatTurnRequest(session_id=sid, message="杨浦区日充电量最高的3个街道"))
        agent.llm_client.enabled = True
        agent.llm_client.api_key = "test-key"
        stale_plan = {
            "action": "execute",
            "tasks": [{
                "task_id": "Q1", "role": "query",
                "question": "2026-09-07 浦东新区负载率超过1%的网格有几个",
                "query_spec": {
                    "district": "浦东新区", "date": "2026-09-07", "metric": "load_ratio",
                    "intent": "filter", "threshold": 0.01, "op": ">", "count_of": "grid_id",
                },
            }],
        }
        with patch("app.agents.graph.nodes.understand.generate_json", AsyncMock(return_value=stale_plan)) as llm:
            data = (await agent.handle_turn(ChatTurnRequest(session_id=sid, message="那浦东新区呢"))).data
        llm.assert_not_awaited()
        assert data.status == "answered"
        out = data.outputs[0]
        spec = out.semantic.query_spec
        assert spec["district"] == "浦东新区"
        assert spec["metric"] == "energy_kwh"
        assert spec["intent"] == "ranking"
        assert spec["top_n"] == 3
        assert "street" in spec["group_by"]
        assert "负载率" not in out.title and "网格" not in out.title
        active = data.snapshot["active_state"]
        assert active["metric"] == "energy_kwh" and active["intent"] == "ranking"
        assert active.get("threshold") is None and active.get("count_of") is None

    asyncio.run(run())


def test_direct_turns_do_not_displace_ordered_data_reference(agent):
    async def run():
        sid = "long"
        first = (await agent.handle_turn(ChatTurnRequest(
            session_id=sid, message="日充电量最高的五个街道", mode="strict",
        ))).data
        expected = [(r["district"], r["street"]) for r in first.table.rows]
        calls = len(agent.ports.calls)
        for i in range(11):
            result = (await agent.handle_turn(ChatTurnRequest(session_id=sid, message="你好"))).data
            assert result.mode == "strict"
        assert len(agent.ports.calls) == calls
        reset_chat_history_store()
        fresh = AgentOrchestrator(ports=agent.ports, settings=agent.settings)
        memory = fresh.memory_manager.load(sid)
        state = memory["active_state"]
        assert len(memory["messages"]) == 8 and memory["summary"]
        assert state["turn_id"] == first.turn_id
        assert state["outputs"][0]["output_id"] == first.primary_output_id
        assert state["outputs"][0]["answer"] == first.outputs[0].answer
        assert state["outputs"][0]["table"]["rows"] == first.table.rows
        assert [(r["district"], r["street"]) for r in state["entities"]] == expected
        data = (await fresh.handle_turn(ChatTurnRequest(session_id=sid, message="它们昨天呢？"))).data
        assert data.mode == "strict"
        assert [(r["district"], r["street"]) for r in data.table.rows] == expected
        assert data.snapshot["active_state"]["data_date"] == "2026-09-06"
        assert len(get_chat_history_store().get_session(sid)["turns"]) == 13

    asyncio.run(run())


def test_early_close_releases_claim_and_only_keeps_verified_outputs(agent):
    async def run():
        sid = "disconnect"
        agent.ports.delays["forecast"] = .8
        request = ChatTurnRequest(
            session_id=sid, message="长海路街道最新的负荷比前五天同期怎样？下个时段有风险吗？",
        )
        stream = agent.stream_turn(request)
        async for event in stream:
            if event["type"] == "start":
                turn_id = event["turn_id"]
            if event["type"] == "partial" and event["output"]["status"] == "ok":
                break
        try:
            with pytest.raises(ChatTurnError) as err:
                await agent.handle_turn(ChatTurnRequest(session_id=sid, message="你好"))
            assert err.value.status_code == 409
        finally:
            await stream.aclose()
        assert make_thread_id(sid, turn_id) not in agent.checkpointer.storage
        stored = get_chat_history_store().get_turn(sid, turn_id)["result"]
        assert stored["status"] == "partial"
        assert [o["status"] for o in stored["outputs"]] == ["ok"]
        assert all(t["status"] not in ("pending", "running") for t in stored["plan"])
        assert (await agent.handle_turn(ChatTurnRequest(session_id=sid, message="你好"))).data.status == "answered"

    asyncio.run(run())


def test_reused_evidence_remains_owned_by_original_turn(agent):
    store = get_chat_history_store()
    payload = {"task_id": "a", "status": "ok", "rows": [{"n": 1}]}
    store.save_evidence("s", "first", "a", "ev", payload)
    with pytest.raises(ValueError):
        store.save_evidence("s", "other", "b", "ev", {"rows": [{"n": 2}]})
    assert store.get_evidence("s", "ev")["turn_id"] == "first"


def test_strict_followup_never_invokes_sql_generation(agent):
    async def run():
        sid = "strict"
        first = (await agent.handle_turn(ChatTurnRequest(
            session_id=sid, message="全市充电桩有多少根", mode="strict",
        ))).data
        assert first.table.rows == [{"pile_count": 250}]
        reset_chat_history_store()
        restarted = AgentOrchestrator(ports=agent.ports, settings=agent.settings)
        restarted.llm_client.enabled = True
        restarted.llm_client.api_key = "test-key"
        question = "按建成年份统计总额定功率"
        execute = {"action": "execute", "tasks": [
            {"task_id": "year", "role": "query", "question": question},
        ]}
        reply = {"action": "direct", "direct_reply": "这个统计暂未覆盖。"}
        with (
            patch("app.agents.graph.nodes.understand.generate_json", AsyncMock(side_effect=[execute, reply])),
            patch("app.agents.query.strategies.generate_json", AsyncMock()) as generate,
            patch("app.agents.query.strategies.probe_json_mode", AsyncMock()) as probe,
        ):
            followup = (await restarted.handle_turn(ChatTurnRequest(session_id=sid, message=question))).data
        assert followup.mode == "strict" and "严格模式" in followup.answer
        assert len(agent.ports.calls) == 1
        probe.assert_not_awaited()
        generate.assert_not_awaited()

    asyncio.run(run())


def test_empty_clears_entities_and_failed_save_rolls_back(agent):
    async def run():
        sid = "empty"
        req = ChatTurnRequest(session_id=sid, message="充电量最高的五个街道")
        await agent.handle_turn(req)
        old = agent.memory_manager.load(sid)["active_state"]
        assert len(old["entities"]) == 5
        with patch.object(agent.memory_manager.store, "save_evidence", side_effect=RuntimeError("test error")):
            failed = await agent.handle_turn(ChatTurnRequest(session_id=sid, message="杨浦区的桩数"))
        assert failed.data.snapshot.get("saved") is False and "未能保存" in failed.data.answer
        assert len(get_chat_history_store().get_session(sid)["turns"]) == 1
        assert agent.memory_manager.load(sid)["active_state"] == old
        agent.ports.scenario = "empty"
        empty = await agent.handle_turn(req)
        assert empty.data.outputs[0].status == "empty"
        anchor = agent.memory_manager.load(sid)["active_state"]
        assert not anchor.get("entities") and not anchor.get("locked_entities")
        assert anchor["turn_id"] == empty.data.turn_id

    asyncio.run(run())


def test_http_disconnect_during_pending_forecast(agent):
    """Use real ASGI disconnect, not just closing the orchestrator generator."""
    async def run():
        agent.ports.delays["forecast"] = 2
        sid = "http-stop"
        request = json.dumps({
            "session_id": sid,
            "message": "长海路街道最新的负荷比前五天同期怎样？下个时段有风险吗？",
        }).encode()
        disconnected = asyncio.Event()
        events = []
        first = True

        async def receive():
            nonlocal first
            if first:
                first = False
                return {"type": "http.request", "body": request, "more_body": False}
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message.get("body"):
                event = json.loads(message["body"])
                events.append(event)
                if event.get("type") == "partial" and event["output"]["status"] == "ok":
                    disconnected.set()

        path = BASE + "/turn"
        scope = {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
            "method": "POST", "scheme": "http", "path": path, "raw_path": path.encode(),
            "query_string": b"", "client": ("127.0.0.1", 12345), "server": ("test", 80),
            "headers": [(b"content-type", b"application/json"), (b"accept", b"application/x-ndjson")],
        }
        await asyncio.wait_for(create_app()(scope, receive, send), 5)
        assert disconnected.is_set() and not any(e["type"] == "final" for e in events)
        stored = get_chat_history_store().get_turn(sid, events[0]["turn_id"])["result"]
        assert stored["status"] == "partial" and len(stored["outputs"]) == 1
        assert stored["outputs"][0]["output_id"] == "comparison"
        assert not agent.checkpointer.storage
        async with client() as http:
            assert (await http.delete(BASE + "/sessions/" + sid)).status_code == 200

    asyncio.run(run())
